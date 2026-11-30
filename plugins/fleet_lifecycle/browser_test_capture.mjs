// Generic export-based React browser tests; no project IDs, feature rules or credentials.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {createRequire} from 'node:module';
import {spawn} from 'node:child_process';
const spec=JSON.parse(fs.readFileSync('/browser/spec.json','utf8'));
const hash=raw=>crypto.createHash('sha256').update(raw).digest('hex');
const actualSources=()=>Object.fromEntries(Object.keys(spec.sources).sort().map(name=>{
 const file=path.join('/workspace',name);
 if(!file.startsWith('/workspace/')||fs.realpathSync(file)!==file)throw Error('source_path_invalid');
 return [name,hash(fs.readFileSync(file))];
}));
if(JSON.stringify(actualSources())!==JSON.stringify(Object.fromEntries(Object.entries(spec.sources).sort())))throw Error('source_hash_mismatch');
const req=createRequire('/workspace/package.json');
const webpack=req('next/dist/compiled/webpack/webpack').webpack;
const out='/tmp/browser-test';fs.mkdirSync(out);
const entry=spec.test_files.map((name,index)=>`import * as test${index} from ${JSON.stringify('/workspace/'+name)};`).join('\n')+
 '\nwindow.__fleetBrowserSuites=['+spec.test_files.map((name,index)=>`{file:${JSON.stringify(name)},exports:test${index}}`).join(',')+'];';
fs.writeFileSync(out+'/entry.mjs',entry);
const sourceAllowlist=new Set(Object.keys(spec.sources).map(name=>'/workspace/'+name));
const stubs=Object.fromEntries(Object.entries(spec.module_stubs||{}).map(([name,target])=>[name+'$','/workspace/'+target]));
const compiler=webpack({mode:'production',target:'web',devtool:false,entry:out+'/entry.mjs',
 output:{path:out,filename:'tests.js'},
 resolve:{extensions:['.tsx','.ts','.jsx','.js','.mjs','.cjs','.json'],modules:['/workspace/node_modules'],alias:{...stubs,'@':'/workspace/src'}},
 module:{rules:[{test:/\.tsx?$/,use:'/browser/loader.cjs'}]},
 plugins:[new webpack.DefinePlugin({'process.env.NODE_ENV':JSON.stringify('production')}),{
  apply(compiler){compiler.hooks.normalModuleFactory.tap('SourceBinding',factory=>{
   factory.hooks.afterResolve.tap('SourceBinding',data=>{
    const resource=data.createData?.resource?.split('?')[0];
    if(!resource)return;
    if(resource===out+'/entry.mjs')return;
    const real=fs.realpathSync(resource);
    if(real.startsWith('/workspace/node_modules/'))return;
    if(real!==resource||!sourceAllowlist.has(real))throw Error('unbound_source_import:'+resource);
   });
  });}
 }],optimization:{minimize:false},performance:{hints:false}});
await new Promise((resolve,reject)=>compiler.run((error,stats)=>{
 if(error||stats.hasErrors())reject(Error(error?.message||stats.toString({all:false,errors:true})));
 else resolve();
}));
await new Promise((resolve,reject)=>compiler.close(error=>error?reject(error):resolve()));
fs.writeFileSync(out+'/index.html','<!doctype html><meta charset="utf-8"><div id="root"></div><script src="./tests.js"></script>');
const chrome=spawn('chromium',['--headless=new','--no-sandbox','--disable-gpu','--disable-dev-shm-usage',
 '--no-first-run','--no-default-browser-check','--remote-debugging-port=0','--user-data-dir=/tmp/browser-profile','about:blank'],{stdio:['ignore','ignore','pipe']});
let diagnostics='';chrome.stderr.on('data',data=>{diagnostics=(diagnostics+data).slice(-4000);});
const sleep=ms=>new Promise(resolve=>setTimeout(resolve,ms));let ws;
try{
 let port;for(let i=0;i<150;i++){
  if(fs.existsSync('/tmp/browser-profile/DevToolsActivePort')){port=fs.readFileSync('/tmp/browser-profile/DevToolsActivePort','utf8').split('\n')[0];break;}
  if(chrome.exitCode!==null)throw Error('browser_exited:'+diagnostics);
  await sleep(100);
 }
 if(!port)throw Error('browser_start_failed:'+diagnostics);
 const targets=await(await fetch('http://127.0.0.1:'+port+'/json/list')).json();const target=targets.find(x=>x.type==='page');
 ws=new WebSocket(target.webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{ws.addEventListener('open',resolve,{once:true});ws.addEventListener('error',reject,{once:true});});
 let id=0;const pending=new Map();const browserErrors=[];
 ws.addEventListener('message',event=>{
  const data=JSON.parse(event.data);
  if(data.method==='Runtime.exceptionThrown')browserErrors.push(data.params.exceptionDetails.text);
  if(data.id&&pending.has(data.id)){
   const value=pending.get(data.id);pending.delete(data.id);clearTimeout(value.timer);
   data.error?value.reject(Error(JSON.stringify(data.error))):value.resolve(data.result);
  }
 });
 const call=(method,params={})=>new Promise((resolve,reject)=>{
  const n=++id;const timer=setTimeout(()=>{pending.delete(n);reject(Error('cdp_timeout:'+method));},20000);
  pending.set(n,{resolve,reject,timer});ws.send(JSON.stringify({id:n,method,params}));
 });
 const evaluate=async expression=>{
  const data=await call('Runtime.evaluate',{expression,returnByValue:true,awaitPromise:true});
  if(data.exceptionDetails)throw Error('browser_test_failed:'+JSON.stringify(data.exceptionDetails).slice(0,3000));
  return data.result.value;
 };
 await call('Page.enable');await call('Runtime.enable');await call('Network.enable');
 await call('Network.setBlockedURLs',{urls:['http://*','https://*']});
 await call('Emulation.setDeviceMetricsOverride',{width:1024,height:1500,deviceScaleFactor:1,mobile:false});
 await call('Page.navigate',{url:'file://'+out+'/index.html'});
 let ready=false;
 for(let i=0;i<100;i++){
  ready=await evaluate('Array.isArray(window.__fleetBrowserSuites)');
  if(ready||browserErrors.length)break;await sleep(100);
 }
 if(!ready||browserErrors.length)throw Error('browser_suite_initialization_failed:'+JSON.stringify(browserErrors));
 const suites=await evaluate('window.__fleetBrowserSuites.map(s=>({file:s.file,names:Object.keys(s.exports).filter(n=>/^test_[A-Za-z0-9_]{1,100}$/.test(n)).sort()}))');
 if(suites.length!==spec.test_files.length||suites.some((s,i)=>s.file!==spec.test_files[i]||s.names.length===0)
   ||suites.reduce((sum,s)=>sum+s.names.length,0)>256)throw Error('browser_tests_missing');
 const tests=[];
 // Counts and transport stay outside the page; each named export must resolve successfully.
 // Helpers execute real CDP input, not synthetic React/DOM event substitutions.
 for(let index=0;index<suites.length;index++)for(const name of suites[index].names){
  await evaluate(`window.__fleetTestInputQueue=[]; window.__fleetTestInputReplies={};
   window.__fleetTestFinished=false;window.__fleetTestFailure=null;
   Promise.resolve().then(()=>window.__fleetBrowserSuites[${index}].exports[${JSON.stringify(name)}]({
    input:request=>new Promise((resolve,reject)=>{const id=window.__fleetTestInputQueue.length;
     window.__fleetTestInputReplies[id]={resolve,reject};window.__fleetTestInputQueue.push({id,request});})
   })).then(()=>{window.__fleetTestFinished=true;},error=>{
    window.__fleetTestFailure=String(error?.stack||error);window.__fleetTestFinished=true;
   }); true`);
  let cursor=0,done=false;
  for(let spin=0;spin<300;spin++){
   const state=await evaluate('({finished:window.__fleetTestFinished,failure:window.__fleetTestFailure,queue:window.__fleetTestInputQueue})');
   if(state.queue.length>256)throw Error('browser_input_limit');
   for(const command of state.queue.slice(cursor)){
    const request=command.request;
    if(request?.method==='insertText'&&typeof request.text==='string'&&request.text.length<=8192){
     await call('Input.insertText',{text:request.text});
    }else if(request?.method==='key'&&['Enter','Tab','ArrowLeft','ArrowRight','Backspace','Delete'].includes(request.key)){
     const key=request.key;
     const modifiers=request.shift===true?8:0;
     const code={Enter:13,Tab:9,ArrowLeft:37,ArrowRight:39,Backspace:8,Delete:46}[key];
     await call('Input.dispatchKeyEvent',{type:'keyDown',key,code:key,modifiers,windowsVirtualKeyCode:code,
      ...(key==='Enter'?{text:'\r',unmodifiedText:'\r'}:{})});
     await call('Input.dispatchKeyEvent',{type:'keyUp',key,code:key,modifiers,windowsVirtualKeyCode:code});
    }else throw Error('browser_input_request_invalid');
    await sleep(20);await evaluate(`window.__fleetTestInputReplies[${command.id}].resolve();true`);cursor++;
   }
   if(state.failure)throw Error('browser_test_failed:'+suites[index].file+':'+name+':'+state.failure.slice(0,3000));
   if(state.finished){done=true;break;}
   await sleep(20);
  }
  if(!done)throw Error('browser_test_timeout:'+name);
  if(browserErrors.length)throw Error('browser_uncaught_exception:'+JSON.stringify(browserErrors));
  tests.push({file:suites[index].file,name});
 }
 await sleep(50);
 if(browserErrors.length)throw Error('browser_uncaught_exception:'+JSON.stringify(browserErrors));
 const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true});
 const sources=actualSources();
 if(JSON.stringify(sources)!==JSON.stringify(Object.fromEntries(Object.entries(spec.sources).sort())))throw Error('source_hash_mismatch');
 console.log(JSON.stringify({tests,sources,browserErrors,screenshotBase64:shot.data}));
}finally{
 if(ws)ws.close();chrome.kill('SIGTERM');await sleep(300);if(chrome.exitCode===null)chrome.kill('SIGKILL');
}

// Trusted transpiler only; application/test source is evaluated inside Chromium.
const ts=require('/workspace/node_modules/typescript');
module.exports=function(source){
 return ts.transpileModule(source,{fileName:this.resourcePath,compilerOptions:{
  jsx:ts.JsxEmit.ReactJSX,module:ts.ModuleKind.ESNext,target:ts.ScriptTarget.ES2022,
  esModuleInterop:true,verbatimModuleSyntax:false,
 }}).outputText;
};

"""Pinned deployment-owned Node/SDK observer; all cloud requests are GET-only."""
import hashlib
import grp
import pwd
import json
import os
from pathlib import Path
import stat
import subprocess

from .controller import Halt, canonical, require, strict_json
from .production import validate_recipe

BRIDGE = r"""
const fs=require('node:fs');
const cfg=JSON.parse(fs.readFileSync(0,'utf8'));
const root=cfg.sdk_root+'/lib';
const {requireAuth}=require(root+'/requireAuth');
const app=require(root+'/gcp/apphosting');
const dev=require(root+'/gcp/devConnect');
const {Client}=require(root+'/apiv2');
const origins=require(root+'/api');
function deny(){throw Error('production_observer_GET_only');}
function readonly(client){
  for(const method of ['post','put','patch','delete'])client[method]=deny;
  const request=client.request.bind(client);
  client.request=(options)=>{if(options.method!=='GET')deny();return request(options);};
  return client;
}
readonly(app.client);readonly(dev.client);
const projectClient=readonly(new Client({urlPrefix:origins.firebaseApiOrigin(),auth:true,apiVersion:'v1beta1'}));
(async()=>{
 await requireAuth({project:cfg.project,nonInteractive:true});
 const [backend,traffic,project,buildList,rolloutList]=await Promise.all([
   app.getBackend(cfg.project,cfg.region,cfg.backend),app.getTraffic(cfg.project,cfg.region,cfg.backend),
   projectClient.get('/projects/'+cfg.project),app.listBuilds(cfg.project,cfg.region,cfg.backend),
   app.listRollouts(cfg.project,cfg.region,cfg.backend),
 ]);
 if(backend.codebase?.repository!==cfg.repository_resource)throw Error('repository_resource_changed');
 const match=/^projects\/([^/]+)\/locations\/([^/]+)\/connections\/([^/]+)\/gitRepositoryLinks\/([^/]+)$/.exec(cfg.repository_resource);
 if(!match||![cfg.project,cfg.project_number].includes(match[1])||match[2]!==cfg.region)throw Error('repository_scope_changed');
 const repository=await dev.getGitRepositoryLink(cfg.project,cfg.region,match[3],match[4]);
 let serving=null;const splits=traffic.current?.splits||[];
 if(splits.length===1){
   const buildMatch=/^projects\/([^/]+)\/locations\/([^/]+)\/backends\/([^/]+)\/builds\/([A-Za-z0-9][A-Za-z0-9._-]*)$/.exec(splits[0].build||'');
   if(!buildMatch||![cfg.project,cfg.project_number].includes(buildMatch[1])||buildMatch[2]!==cfg.region||buildMatch[3]!==cfg.backend)throw Error('serving_resource_changed');
   const value=await app.getBuild(cfg.project,cfg.region,cfg.backend,buildMatch[4]);
   serving={name:value.name,state:value.state,sourceHash:value.source?.codebase?.hash};
 }
 const output={
   project:{projectId:project.body.projectId,projectNumber:project.body.projectNumber},
   backend:{name:backend.name,uri:backend.uri,repository:backend.codebase?.repository,
            rootDirectory:backend.codebase?.rootDirectory,reconciling:backend.reconciling},
   repository:{name:repository.name,cloneUri:repository.cloneUri},
   traffic:{name:traffic.name,reconciling:traffic.reconciling,rolloutPolicy:traffic.rolloutPolicy,current:traffic.current},
   serving,builds:(buildList.builds||[]).map(value=>({name:value.name,state:value.state,sourceHash:value.source?.codebase?.hash})),
   rollouts:(rolloutList.rollouts||[]).map(value=>({name:value.name,build:value.build,state:value.state})),
   unreachable:[...(buildList.unreachable||[]),...(rolloutList.unreachable||[])],
 };
 process.stdout.write(JSON.stringify(output));
})().catch(()=>{process.stderr.write('production_observation_failed\n');process.exitCode=1;});
"""


class FirebaseObservation:
    def __init__(self, plan, runtime, recipe):
        self.plan, self.recipe = plan, recipe['production']
        validate_recipe(self.recipe)

    @staticmethod
    def _trusted(info):
        mode, uid = stat.S_IMODE(info.st_mode), os.getuid()
        if info.st_uid not in {0, uid} or mode & 0o002:
            return False
        if mode & 0o020:
            if info.st_uid != uid or info.st_gid != os.getgid():
                return False
            name = pwd.getpwuid(uid).pw_name
            if set(grp.getgrgid(info.st_gid).gr_mem) - {name}:
                return False
            if any(user.pw_gid == info.st_gid and user.pw_uid != uid for user in pwd.getpwall()):
                return False
        return True

    @staticmethod
    def _directory(path):
        info = path.lstat()
        require(stat.S_ISDIR(info.st_mode) and not path.is_symlink() and FirebaseObservation._trusted(info),
                'production_sdk_changed')

    @staticmethod
    def _file(path, expected, *, executable=False, capture=False):
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, 'rb') as stream:
            before = os.fstat(stream.fileno())
            require(stat.S_ISREG(before.st_mode) and FirebaseObservation._trusted(before)
                    and before.st_size <= 256*1024*1024
                    and (not executable or bool(before.st_mode & 0o111)), 'production_sdk_changed')
            checksum = hashlib.file_digest(stream, 'sha256').hexdigest()
            after = os.fstat(stream.fileno())
            require(checksum == expected and before.st_ino == after.st_ino and before.st_size == after.st_size
                    and before.st_mtime_ns == after.st_mtime_ns, 'production_sdk_changed')
            if capture:
                require(before.st_size <= 128*1024, 'production_sdk_changed')
                stream.seek(0); return stream.read()
        return None

    def _identity(self):
        cfg = self.recipe
        node, sdk = Path(cfg['node_binary']), Path(cfg['sdk_root'])
        self._directory(node.parent); self._directory(sdk)
        self._file(node, cfg['node_sha256'], executable=True)
        package = None
        for name, expected in cfg['sdk_files'].items():
            path = sdk/name
            parent = path.parent
            while parent != sdk:
                self._directory(parent); parent = parent.parent
            value = self._file(path, expected, capture=name == 'package.json')
            if value is not None: package = strict_json(value)
        require(isinstance(package, dict) and package.get('version') == cfg['sdk_version'], 'production_sdk_changed')

    def observe(self):
        self._identity()
        env = {'HOME': str(Path.home()), 'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8',
               'CI': '1', 'NO_UPDATE_NOTIFIER': '1'}
        result = subprocess.run([self.recipe['node_binary'], '-e', BRIDGE],
            input=canonical(self.recipe), env=env, cwd=self.plan.data['workspace'],
            capture_output=True, timeout=120)
        if result.returncode != 0: raise OSError('production observation transport failed')
        require(len(result.stdout) <= 512*1024 and len(result.stderr) <= 64*1024, 'production_observation_output_limit')
        try:
            value = json.loads(result.stdout)
        except (UnicodeError, ValueError) as exc:
            raise Halt('production_observation_invalid') from exc
        require(isinstance(value, dict), 'production_observation_invalid')
        self._identity()
        return value

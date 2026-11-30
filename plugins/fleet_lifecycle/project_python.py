"""Credential-free Python-project tests using a deployment-pinned image.

The controller streams exact Git inputs, not a checkout or profile mount. Image
contents/dependencies are deployment-owned; there is no acquisition phase here.

A deployment-owned project verification profile may declare exactly ``lane``
(``python_project``), immutable ``image`` ID, absolute image-local ``python`` path,
and sorted ``manifest_files`` including ``pyproject.toml``. Optional ``cache_env``
contains only cache-directory variables rooted at immutable `/opt/fleet-cache`
image paths; it cannot supply credentials, imports, proxies or host mounts.
A task selects only
that profile's identifier and its reviewed test files. This lane does not use
Hermes's canonical test script or mount Hermes's dependency environment.

The image must already contain the project's dependencies and Pytest. Tests run
with an empty inherited environment, no network, no host mounts, nonroot UID and
bounded tmpfs/resources. Project Pytest configuration is retained except that
``addopts`` is cleared to prevent hidden selection filters; basetemp/JUnit paths
are explicitly disposable. Existing application tests still need task-appropriate
fakes. An image dependency probe or synthetic qualification is not application
coverage, project onboarding, live execution or automatic handoff acceptance.
"""
from __future__ import annotations

import base64
import io
import os
from pathlib import Path
import tarfile
import uuid

from plugins.fleet_lifecycle.controller import (
    Halt, absolute, canonical, digest, fields, relative, require, strict_json, token,
)


def validate_contract(spec):
    fields({key: value for key, value in spec.items() if key != 'cache_env'},
           'lane image python manifest_files')
    require(spec['lane'] == 'python_project', 'invalid_plan')
    token(spec['image'], r'sha256:[0-9a-f]{64}', 71)
    absolute(spec['python'])
    paths = spec['manifest_files']
    require(isinstance(paths, list) and 1 <= len(paths) <= 8, 'invalid_plan')
    for path in paths:
        relative(path)
    require(paths == sorted(set(paths)) and 'pyproject.toml' in paths, 'invalid_plan')
    if 'cache_env' in spec:
        require(isinstance(spec['cache_env'], dict) and len(spec['cache_env']) <= 8, 'invalid_plan')
        for key, value in spec['cache_env'].items():
            token(key, r'(?:[A-Z][A-Z0-9_]{0,47}_CACHE_DIR|XDG_CACHE_HOME)', 64)
            absolute(value)
            require(Path(value).is_relative_to('/opt/fleet-cache'), 'invalid_plan')


def pytest_argv(python, test_files):
    # Import the trusted image's Pytest before adding the disposable source root.
    # Otherwise a candidate pytest.py could replace the test framework itself.
    dispatch = ('import os, sys, pytest; sys.path.insert(0, os.getcwd()); '
                'raise SystemExit(pytest.main(sys.argv[1:]))')
    return [python, '-I', '-c', dispatch, '-q', '-o', 'addopts=',
            '--basetemp=/var/tmp/pytest', '--junitxml=/var/tmp/result.xml', *test_files]


# This trusted program executes only inside the disposable network-none image.
# Source/test code is never imported by the host controller.
CONTAINER = r'''
import base64, hashlib, json, os, pathlib, subprocess, sys, tarfile
os.mkdir('/var/tmp/input')
with tarfile.open(fileobj=sys.stdin.buffer, mode='r|') as bundle:
    bundle.extractall('/var/tmp/input', filter='data')
cfg=json.loads(pathlib.Path('/var/tmp/input/config.json').read_text())
source=pathlib.Path('/var/tmp/source');source.mkdir()
with tarfile.open('/var/tmp/input/base.tar') as archive:
    archive.extractall(source, filter='data')
for item in cfg['manifest']:
    path=source/item['path']
    for ancestor in [path,*path.parents]:
        if ancestor==source.parent:break
        if ancestor.is_symlink():raise RuntimeError('unsafe overlay')
    raw=base64.b64decode(item['bytes'],validate=True)
    if hashlib.sha256(raw).hexdigest()!=item['sha256']:raise RuntimeError('overlay identity changed')
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(raw);path.chmod(0o644)
os.mkdir('/var/tmp/home')
env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':'/var/tmp/home',
     'PYTHONDONTWRITEBYTECODE':'1','TZ':'UTC','LANG':'C.UTF-8'}
env.update(cfg['cache_env'])
# Dependency provisioning is forbidden. Fail before tests if the pinned image
# lacks its promised pytest environment.
subprocess.run([cfg['python'],'-I','-c','import pytest'],cwd=source,env=env,check=True,timeout=15)
# Keep the frozen project's import/test configuration, but do not inherit
# addopts that could filter out the explicitly selected test files.
args=cfg['test_argv']
with open('/var/tmp/stdout','wb') as out,open('/var/tmp/stderr','wb') as err:
    result=subprocess.run(args,cwd=source,env=env,stdout=out,stderr=err,timeout=cfg['seconds'])
packet={}
for key,filename in [('junit','result.xml'),('stdout','stdout'),('stderr','stderr')]:
    with open('/var/tmp/'+filename,'rb') as stream:raw=stream.read(1024*1024+1)
    if len(raw)>1024*1024:raise RuntimeError('receipt limit')
    packet[key]=base64.b64encode(raw).decode()
print(json.dumps(packet,separators=(',',':')))
raise SystemExit(result.returncode)
'''


class PythonProjectVerifier:
    def __init__(self, runtime):
        self.runtime = runtime

    def verify(self, state):
        from plugins.fleet_lifecycle import runtime as module
        from plugins.fleet_lifecycle.controller import verification_lane
        rt, p = self.runtime, self.runtime.p
        require(p.get('schema') == 2 and verification_lane(p) == 'python_project', 'verification_failed')
        require(os.getuid() != 0, 'verification_failed')
        spec = p['verification']
        before = rt.git.capture(p)
        require(before == state['snapshot'], 'verification_failed')
        manifests = {}
        for path in spec['manifest_files']:
            raw = rt.git.base_blob(p['base'], path)
            require(raw is not None, 'verification_failed')
            manifests[path] = digest(raw)
        inspection = module.run([rt.docker, 'image', 'inspect', '--format={{.Id}}', spec['image']],
                                cwd='/', env=rt.env, seconds=15)
        require(inspection.returncode == 0 and inspection.stdout.decode().strip() == spec['image'],
                'verification_failed')
        base = module.archive_snapshot(rt.git, p['base'], scratch_mb=p['resources']['scratch_mb'])
        require(len(base) <= min(128 * 1024 * 1024, p['resources']['scratch_mb'] * 512 * 1024),
                'verification_failed')
        module.validate_archive(rt.git, p['base'], base)
        config = {'manifest': before['manifest'], 'test_files': p['test_files'],
                  'test_argv': pytest_argv(spec['python'], p['test_files']),
                  'cache_env': dict(spec.get('cache_env', {})),
                  'python': spec['python'], 'seconds': p['resources']['seconds']}
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as bundle:
            for filename, raw in [('base.tar', base), ('config.json', canonical(config))]:
                info = tarfile.TarInfo(filename)
                info.size, info.mode = len(raw), 0o444
                bundle.addfile(info, io.BytesIO(raw))
        packet = stream.getvalue()
        require(len(packet) <= 132 * 1024 * 1024, 'verification_failed')
        action = uuid.uuid4().hex
        name, label = 'hermes-fleet-' + action, rt.plan.digest + '-' + action
        evidence = Path(p['state_root']) / ('action-' + action)
        evidence.mkdir(mode=0o700)
        r = p['resources']
        argv = [rt.docker, 'run', '--interactive', '--pull=never', '--name', name,
                '--label', 'hermes.fleet.action=' + label, '--network=none', '--read-only',
                '--cap-drop=ALL', '--security-opt=no-new-privileges', '--user', f'{os.getuid()}:{os.getgid()}',
                '--cpus', str(r['cpus']), '--memory', str(r['memory_mb']) + 'm',
                '--memory-swap', str(r['memory_mb']) + 'm', '--pids-limit', str(r['pids']),
                '--ulimit', 'fsize={0}:{0}'.format(r['scratch_mb'] * 1024 * 1024),
                '--tmpfs', '/tmp:rw,noexec,nosuid,nodev,size=128m',
                '--tmpfs', f"/var/tmp:rw,noexec,nosuid,nodev,size={r['scratch_mb']}m,mode=1777",
                '--entrypoint', '/usr/bin/env', spec['image'], '-i', 'PATH=/usr/local/bin:/usr/bin:/bin',
                'HOME=/var/tmp/home', 'PYTHONDONTWRITEBYTECODE=1', spec['python'], '-I', '-c', CONTAINER]
        resource = {'kind': 'container', 'name': name, 'label': label}
        rt.own(state, resource)
        try:
            result = module.run(argv, cwd='/', env=rt.env, seconds=r['seconds'] + 25,
                                stdin=packet, input_limit=132 * 1024 * 1024)
        finally:
            module.DockerVerifier(rt).owned_remove(name, label)
            rt.release(state, resource)
        try:
            output = strict_json(result.stdout)
            fields(output, 'junit stdout stderr')
            decoded = {key: base64.b64decode(value, validate=True) for key, value in output.items()}
        except (ValueError, TypeError):
            raise Halt('verification_failed') from None
        require(all(len(raw) <= 1024 * 1024 for raw in decoded.values()), 'verification_failed')
        for key, filename in [('junit', 'junit.xml'), ('stdout', 'stdout.log'), ('stderr', 'stderr.log')]:
            (evidence / filename).write_bytes(decoded[key])
        require(result.returncode == 0, 'verification_failed')
        count = module.junit_proof(decoded['junit'], False, '')
        require(rt.git.capture(p) == before, 'verification_failed')
        receipt = {'action': action, 'lane': 'python_project', 'manifest_hash': before['manifest_hash'],
                   'base': p['base'], 'test_files': list(p['test_files']), 'manifest_files': manifests,
                   'image': spec['image'], 'python': spec['python'], 'returncode': result.returncode,
                   'cache_env': config['cache_env'],
                   'collected': count, 'junit_hash': digest(decoded['junit']),
                   'stdout_hash': digest(decoded['stdout']), 'stderr_hash': digest(decoded['stderr']),
                   'resources': r, 'container': name, 'label': label,
                   'networkless_verification': True, 'cleanup': 'owned_removed', 'scratch': 'bounded_tmpfs'}
        (evidence / 'receipt.json').write_bytes(canonical(receipt))
        return [receipt]

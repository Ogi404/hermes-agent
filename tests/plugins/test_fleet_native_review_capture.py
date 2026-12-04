"""Private capture precedes native result validation; no IPC or subscriptions."""
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from plugins.fleet_lifecycle import reviewer

SOURCE = '''
class NativeFailure(Exception):
    def __init__(self, reason):
        self.reason = reason

class FleetClaudeCLIClient:
    @staticmethod
    def _communicate_bounded(process, payload, deadline):
        output = bytearray()
        output.extend(process.raw)
        if process.returncode != 0:
            raise NativeFailure("cli_exit_failure")
        return output.decode("utf-8", errors="strict")

    def _run(self, arguments, payload, deadline):
        return self._communicate_bounded(self.process, payload, deadline)
'''


def capture_dir(tmp_path):
    directory = tmp_path / 'capture'
    directory.mkdir(mode=0o700)
    return directory


def install(client, module, directory):
    fn = getattr(reviewer, 'install_native_capture', None)
    assert callable(fn), 'native output is discarded before helper validation'
    fn(client, module, SOURCE.encode(), directory)
    return fn


@pytest.mark.parametrize('raw,code', [(b'{"result":"unit"}',0), (b'invalid-json-unit',0),
                                     (b'private-unit-nonzero',1), (b'\xff',0)])
def test_native_stdout_survives_nonzero_or_decode_failure_before_result_validation(tmp_path, raw, code):
    module = ModuleType('unit_capture_native'); exec(SOURCE, module.__dict__)
    client = module.FleetClaudeCLIClient(); client.process = SimpleNamespace(raw=raw, returncode=code)
    directory = capture_dir(tmp_path)
    install(client, module, directory)
    try:
        result = client._run(['--print'], b'unit-only', 900)
        assert result.encode() == raw
    except (module.NativeFailure, UnicodeDecodeError):
        assert code != 0 or raw == b'\xff'
    path = directory / 'native-response.bin'
    assert path.read_bytes() == raw and path.stat().st_mode & 0o777 == 0o600
    record = json.loads((directory / 'native-response.json').read_bytes())
    assert record['bytes'] == record['retained_bytes'] == len(raw)
    assert record['returncode'] == code and not record['raw_disclosed']
    assert not record['truncated']


def test_capture_never_retains_auth_or_stderr_and_never_overwrites(tmp_path):
    module = ModuleType('unit_capture_native'); exec(SOURCE, module.__dict__)
    client = module.FleetClaudeCLIClient()
    client.process = SimpleNamespace(raw=b'PRIVATE_UNIT_AUTH_MARKER', returncode=0)
    directory = capture_dir(tmp_path)
    install(client, module, directory)
    client._run(['auth','status','--json'], b'', 900)
    assert not list(directory.iterdir()), 'authentication output must never be retained'
    client.process.raw = b'unit-first-response'
    client._run(['--print'], b'unit-only', 900)
    before = {p.name:p.read_bytes() for p in directory.iterdir()}
    assert set(before) == {'native-response.bin', 'native-response.json'}
    client.process.raw = b'unit-second-response'
    with pytest.raises(FileExistsError):
        client._run(['--print'], b'unit-only', 900)
    assert {p.name:p.read_bytes() for p in directory.iterdir()} == before
    assert not any(b'PRIVATE_UNIT_AUTH_MARKER' in p.read_bytes() for p in directory.iterdir())

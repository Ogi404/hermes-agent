"""Default constrained Linear closure adapter; remote RPC and normalization doubled."""
import copy
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from plugins.fleet_lifecycle.controller import Halt
from plugins.fleet_lifecycle import brief, held_brief


def module():
    assert importlib.util.find_spec('plugins.fleet_lifecycle.delivery_linear') is not None, 'missing constrained Linear closure transport'
    from plugins.fleet_lifecycle import delivery_linear
    return delivery_linear


def fixture(tmp_path,monkeypatch):
    module()
    from tools import mcp_tool_discovery,mcp_tool_lifecycle
    calls=[]
    monkeypatch.setattr(mcp_tool_discovery,'discover_mcp_tools',lambda **kw:calls.append(('discover',kw)))
    monkeypatch.setattr(mcp_tool_lifecycle,'shutdown_mcp_servers',lambda:calls.append(('shutdown',)))
    contract={'issue_id':'FIX-1','linear_id':'fixture-uuid'}
    raw={'id':'FIX-1','uuid':'fixture-uuid','title':'fixture source','status':'Todo','statusType':'unstarted'}
    normalized={'actual_fixture_normalization':True}
    def call(name,args):
        calls.append((name,copy.deepcopy(args)))
        if name=='get_issue':return copy.deepcopy(raw)
        assert name=='save_issue' and args=={'id':'fixture-uuid','state':'Done'}
        return {'id':'FIX-1'}
    monkeypatch.setattr(brief,'_linear_call',call)
    monkeypatch.setattr(held_brief,'normalize_installed_source',lambda home,policy,slug,board,issue:normalized)
    home=str(tmp_path/'director')
    plan=SimpleNamespace(data={'board':'fixture','branch':'fixture/source','profiles':{'director':{'home':home}}})
    policy={'installation':{'profiles':{'director':{'home':home}}}}
    runtime=SimpleNamespace(principal=lambda:calls.append(('principal',)))
    return plan,runtime,{'delivery':{'schema':1,'mode':'owner_live_then_linear','completed_state':'Done'}},policy,contract,calls,raw,normalized


def test_default_adapter_uses_only_bound_get_and_single_state_update_then_shutdown(tmp_path,monkeypatch):
    plan,runtime,recipe,policy,contract,calls,raw,normalized=fixture(tmp_path,monkeypatch)
    owner=module().LinearClosure(plan,runtime,recipe,policy,contract)
    assert owner.inspect()=={'detail':raw,'normalized':normalized}
    owner.complete()
    rpc=[item for item in calls if item[0] in {'get_issue','save_issue'}]
    assert [item[0] for item in rpc]==['get_issue','save_issue']
    assert rpc[0][1]['id']=='FIX-1' and 'completedAt' in rpc[0][1]['fields']
    assert rpc[1][1]=={'id':'fixture-uuid','state':'Done'}
    assert sum(item[0]=='shutdown' for item in calls)==2


@pytest.mark.parametrize('code',['brief_linear_failed','interrupted_action'])
def test_uncertain_source_rpc_failure_is_exposed_for_readback_not_replayed(tmp_path,monkeypatch,code):
    plan,runtime,recipe,policy,contract,calls,raw,normalized=fixture(tmp_path,monkeypatch)
    owner=module().LinearClosure(plan,runtime,recipe,policy,contract)
    def uncertain(name,args):
        calls.append((name,args));raise Halt(code)
    monkeypatch.setattr(brief,'_linear_call',uncertain)
    error,reason=(Halt,'interrupted_action') if code=='interrupted_action' else (OSError,'uncertain')
    with pytest.raises(error,match=reason):owner.complete()
    assert sum(item[0]=='save_issue' for item in calls)==1 and calls[-1]==('shutdown',)


def test_default_adapter_rejects_other_profile_home_before_remote_transport(tmp_path,monkeypatch):
    plan,runtime,recipe,policy,contract,calls,raw,normalized=fixture(tmp_path,monkeypatch)
    policy['installation']['profiles']['director']['home']=str(tmp_path/'other')
    with pytest.raises(Halt,match='delivery_principal_changed'):
        module().LinearClosure(plan,runtime,recipe,policy,contract)
    assert not any(item[0]=='discover' for item in calls)



@pytest.mark.parametrize('error',[RuntimeError('fixture transport failure'),Halt('brief_linear_unavailable'),Halt('brief_linear_failed')])
def test_tracker_read_transport_failures_are_typed_unavailable_and_shutdown(tmp_path,monkeypatch,error):
    plan,runtime,recipe,policy,contract,calls,raw,normalized=fixture(tmp_path,monkeypatch)
    owner=module().LinearClosure(plan,runtime,recipe,policy,contract)
    def unavailable(name,args):
        calls.append((name,args));raise error
    monkeypatch.setattr(brief,'_linear_call',unavailable)
    with pytest.raises(OSError,match='read unavailable'):owner.inspect()
    assert sum(item[0]=='get_issue' for item in calls)==1
    assert not any(item[0]=='save_issue' for item in calls) and calls[-1]==('shutdown',)


@pytest.mark.parametrize('bad',['identity','normalization','interrupt'])
def test_tracker_read_identity_and_control_rejections_are_not_retryable(tmp_path,monkeypatch,bad):
    plan,runtime,recipe,policy,contract,calls,raw,normalized=fixture(tmp_path,monkeypatch)
    owner=module().LinearClosure(plan,runtime,recipe,policy,contract)
    reason='interrupted_action' if bad=='interrupt' else 'delivery_source_changed'
    if bad=='identity':raw['uuid']='foreign'
    elif bad=='normalization':
        def reject(*args):raise Halt('delivery_source_changed')
        monkeypatch.setattr(held_brief,'normalize_installed_source',reject)
    else:
        def interrupted(*args):raise Halt('interrupted_action')
        monkeypatch.setattr(brief,'_linear_call',interrupted)
    with pytest.raises(Halt,match=reason):owner.inspect()

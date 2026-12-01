"""Default public eligibility path; only external MCP and normalization doubled."""
from pathlib import Path

import pytest

from hermes_cli import kanban_db_connect as kbc
from hermes_cli.kanban_human_gate import decide_gate
from plugins.fleet_lifecycle import flow, brief, held_brief
from tests.hermes_cli.test_kanban_fleet_contract_guard import fleet_home as fleet_home
from tests.plugins.test_fleet_task_intake import source as source
from tests.plugins.test_fleet_task_staging import staging as staging
from tests.plugins.test_fleet_held_scope_preparation import held_staging as held_staging
from tests.plugins.test_fleet_held_eligibility_preparation import held as held
from tests.plugins.test_fleet_held_eligibility_publication import prepared as prepared
from tests.plugins.test_fleet_flow_approval_resume import waiting


@pytest.mark.parametrize('driver',['direct','recurring'])
def test_real_default_approval_continuation_supplies_transport_without_replacing_publisher(prepared,monkeypatch,driver):
    policy,row,proposal,runtime,result,detail,operations,read,update,normalize=prepared
    waiting(prepared)
    from tools import mcp_tool_discovery,mcp_tool_lifecycle
    transport=[]
    monkeypatch.setattr(mcp_tool_discovery,'discover_mcp_tools',lambda **kw:transport.append(('discover',kw)))
    monkeypatch.setattr(mcp_tool_lifecycle,'shutdown_mcp_servers',lambda:transport.append(('shutdown',)))
    monkeypatch.setattr(held_brief,'normalize_installed_source',lambda home,p,slug,board,issue:normalize(issue))
    def linear(name,args):
        transport.append((name,args))
        if name=='get_issue':return read(args['id'])
        assert name=='save_issue' and args['labels']==['agent-ready']
        return update(args['id'])
    monkeypatch.setattr(brief,'_linear_call',linear)
    with kbc.connect() as conn:
        decide_gate(conn,result['gate_task_id'],stage='push',decision='approve',sha=result['source_sha'],
                    actor=policy['approval']['actor'],platform='slack')
    if driver=='direct':out=flow.tick_flow(policy,row['id'],board='default',runtime_factory=runtime)
    else:
        actual=flow.tick_flow
        monkeypatch.setattr(flow,'tick_flow',lambda p,task_id,*,board:actual(p,task_id,board=board,runtime_factory=runtime))
        from plugins.fleet_lifecycle.flow_worker import worker_pass
        batch=worker_pass(policy,max_steps=1)
        assert batch['steps']==1
        out=batch['flows'][0]
    assert out['stage']=='fresh_staging',out
    assert sum(op[0]=='update' for op in operations)==1
    assert transport[0]==('discover',{'allowed_mcp_names':['linear']})
    assert transport[-1]==('shutdown',)
    with kbc.connect() as conn:
        after=dict(conn.execute('SELECT * FROM tasks WHERE id=?',(row['id'],)).fetchone())
        assert after['status']=='blocked' and after['body']!=row['body']
        assert all(value==after[key] for key,value in row.items() if key!='body')
        assert not conn.execute('SELECT 1 FROM task_runs').fetchone()
    assert not Path(row['workspace_path']).exists()

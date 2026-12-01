"""Constrained existing-issue closure; no issue creation, content edits or replay."""
from pathlib import Path

from .controller import Halt, require
from .delivery import validate_recipe

READ_FIELDS = ['id','uuid','title','description','status','statusType','labels','relations','url',
               'updatedAt','completedAt','project','projectId','team','teamId','assigneeId','delegateId']


class LinearClosure:
    def __init__(self, plan, runtime, recipe, policy, contract):
        runtime.principal(); validate_recipe(recipe['delivery'])
        self.plan, self.policy, self.contract, self.recipe = plan, policy, contract, recipe['delivery']
        self.home = Path(plan.data['profiles']['director']['home'])
        require(str(self.home) == policy['installation']['profiles']['director']['home'], 'delivery_principal_changed')

    @staticmethod
    def _rpc(name, arguments):
        from tools.mcp_tool_discovery import discover_mcp_tools
        from tools.mcp_tool_lifecycle import shutdown_mcp_servers
        from .brief import _linear_call
        try:
            discover_mcp_tools(allowed_mcp_names=['linear'])
            return _linear_call(name, arguments)
        finally:
            shutdown_mcp_servers()

    def inspect(self):
        from .held_brief import normalize_installed_source
        try:
            raw = self._rpc('get_issue', {'id':self.contract['issue_id'], 'fields':READ_FIELDS,
                'includeRelations':True, 'includeCustomerNeeds':False, 'includeReleases':False})
        except Exception as exc:
            if isinstance(exc, Halt) and exc.code not in {'brief_linear_unavailable', 'brief_linear_failed'}:
                raise
            raise OSError('delivery source read unavailable') from exc
        require(isinstance(raw, dict) and raw.get('id') == self.contract['issue_id']
                and raw.get('uuid') == self.contract['linear_id'], 'delivery_source_changed')
        normalized = normalize_installed_source(self.home, self.policy, self.plan.data['branch'].split('/',1)[0],
                                              self.plan.data['board'], raw)
        require(isinstance(normalized, dict), 'delivery_source_changed')
        # Producer fetch time changes on every read; it is not issue identity
        # and is excluded by the owning native contract hash as well.
        normalized = {key:value for key,value in normalized.items() if key != 'fetched_at'}
        return {'detail':raw, 'normalized':normalized}

    def complete(self):
        try:
            reply = self._rpc('save_issue', {'id':self.contract['linear_id'], 'state':self.recipe['completed_state']})
            require(isinstance(reply, dict) and reply.get('id') in {self.contract['issue_id'], self.contract['linear_id']},
                    'delivery_source_reply_invalid')
        except Exception as exc:
            if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                raise
            raise OSError('delivery source update reply uncertain') from exc

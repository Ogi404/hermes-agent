"""Mechanical source-bound target publisher; production authority lives elsewhere."""
import re

from .controller import Halt, require
from .merge_git import GitMergeStager
from .publication_github import GitHubPublication


class GitHubProduction(GitHubPublication):
    def _artifact(self, artifact):
        require(self.registered is not None and isinstance(artifact, dict)
                and GitMergeStager(self.plan, self.runtime, self.registered).inspect() == artifact,
                'production_merge_artifact_changed')
        require(artifact.get('state') == 'merged' and artifact.get('head') == self.registered['head']
                and artifact.get('base') == self.plan.data['base'], 'production_merge_artifact_changed')

    def publish_merge(self, artifact):
        self._artifact(artifact)
        require(self.inspect_source(self.registered) == {'target': self.plan.data['base'],
                'branch': self.registered['head']}, 'production_remote_changed')
        self.runtime.git.guard(self.plan.data['branch'], self.registered['head'])
        self.runtime.git.clean()
        try:
            self.runtime.git.call('push', 'origin', artifact['sha']+':refs/heads/'+self.recipe['target_branch'])
        except Exception as exc:
            if isinstance(exc, Halt) and exc.code == 'interrupted_action':
                raise
            raise OSError('production target push reply uncertain') from exc

    def verify_merged(self, pr, head, body, artifact):
        self._artifact(artifact)
        expected = {'target': artifact['sha'], 'branch': head}
        require(self.inspect_source(self.registered) == expected, 'production_remote_changed')
        prefix = 'https://github.com/'+self.recipe['repository']+'/pull/'
        require(isinstance(pr, dict) and isinstance(pr.get('url'), str) and pr['url'].startswith(prefix)
                and re.fullmatch(r'[1-9][0-9]*', pr['url'][len(prefix):]), 'production_pr_changed')
        number = int(pr['url'][len(prefix):])
        observed = self._pr(number)
        # The API retains the PR's original base SHA after a normal Git merge.
        require(observed['url'] == pr['url'] and observed['head'] == head
                and observed['head_branch'] == self.plan.data['branch'] and observed['base'] == self.plan.data['base']
                and observed['target_branch'] == self.recipe['target_branch']
                and observed['draft'] is False and observed['state'] in {'open', 'closed'}
                and observed['body'] == body and observed['files'] == self.plan.data['candidate_paths'],
                'production_pr_changed')
        canonical = self._run(['api', 'repos/'+self.recipe['repository']+'/pulls/'+str(number)])
        require(isinstance(canonical, dict) and canonical.get('number') == number
                and canonical.get('html_url') == pr['url'] and canonical.get('body') == body
                and isinstance(canonical.get('head'), dict) and canonical['head'].get('sha') == head
                and canonical['head'].get('ref') == self.plan.data['branch']
                and isinstance(canonical.get('base'), dict) and canonical['base'].get('sha') == self.plan.data['base']
                and canonical['base'].get('ref') == self.recipe['target_branch'] and canonical.get('draft') is False,
                'production_pr_changed')
        if observed['state'] == 'open' and canonical.get('state') == 'open' and canonical.get('merged') is False:
            raise OSError('production canonical merge index pending')
        require(canonical.get('state') == 'closed' and canonical.get('merged') is True
                and canonical.get('merge_commit_sha') == artifact['sha'], 'production_pr_changed')
        require(self._refs() == expected, 'production_remote_changed')
        return {**observed, 'state': canonical['state'], 'merged': canonical['merged'], 'merge_sha': canonical['merge_commit_sha']}

"""Deployment-owned recipe selection; inspection never creates runtime authority."""
from __future__ import annotations

import copy

from plugins.fleet_lifecycle.controller import (
    canonical, digest, read_regular, require, safe_path, strict_json, token, verification_lane,
)


def validate_profiles(profiles):
    require(isinstance(profiles, dict) and 0 < len(profiles) <= 16, 'invalid_plan')
    for name, verification in profiles.items():
        token(name, r'[a-z][a-z0-9_-]{0,63}')
        require(verification is None or isinstance(verification, dict), 'invalid_plan')


def select_profile(project, name):
    token(name, r'[a-z][a-z0-9_-]{0,63}')
    profiles = project.get('verification_profiles', {})
    require(name in profiles, 'unsupported_verification_profile')
    validate_profiles(profiles)
    return copy.deepcopy(profiles[name])


def capability_report(policy, slug, *, board):
    from plugins.fleet_lifecycle.intake import project_policy
    project = project_policy(policy, slug, board=board)
    profiles = []
    for name, verification in sorted(project.get('verification_profiles', {}).items()):
        # This validates configured recipe syntax only. It does not certify that
        # an image, dependency environment or task-specific coverage is ready.
        probe = {'schema': 2, 'mutation': None, 'candidate_paths': ['src/app/page.tsx'],
                 'resources': policy['installation']['resources']}
        if verification is not None:
            probe['verification'] = verification
            if 'browser_tests' in verification:
                # Syntax-only test-shape sentinel; no fixture or task is created.
                probe['test_files'] = ['src/capability.test.tsx']
        profiles.append({'id': name, 'lane': verification_lane(probe), 'requires_tests': True})
    return {'stage': 'verification_capabilities', 'project': slug, 'board': board,
            'source_branch': project['source_branch'], 'policy_sha256': digest(canonical(policy)),
            'profiles': profiles, 'execution_authorized': False}


def capabilities_command(args):
    from hermes_constants import get_hermes_home
    path = safe_path(get_hermes_home() / 'fleet-lifecycle-policy.json', private=True)
    policy = strict_json(read_regular(path, 128 * 1024))
    print(canonical(capability_report(policy, args.project, board=args.board)).decode())
    return 0

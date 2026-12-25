(function (root) {
  function runEvidence(repository, runId) {
    const slug = repository.split('/').map(encodeURIComponent).join('/');
    return 'https://api.gitcode.com/api/v8/repos/' + slug + '/actions/runs/' + encodeURIComponent(runId);
  }

  function project(snapshot) {
    const index = {
      actions_snapshot: true,
      start_ms: Date.parse(snapshot.window.start_at),
      end_ms: Date.parse(snapshot.window.end_at),
      generated_at: snapshot.collected_at,
      snapshot_id: snapshot.snapshot_id || null,
      repositories: [],
    };
    const snapshots = {};
    for (const {meta, prs} of Object.values(snapshot.repositories)) {
      const name = meta.repository.split('/').at(-1);
      index.repositories.push({name, repository: meta.repository, status: 'success'});
      snapshots[name] = {
        meta: {...meta, branch: [...new Set(prs.map(pr => pr.base_branch))].join(', '),
          start_ms: index.start_ms, end_ms: index.end_ms, collected_at: index.generated_at,
          snapshot_id: index.snapshot_id},
        prs: prs.map(pr => {
          const events = [{id: 'create', kind: 'create', time_ms: pr.created_ms, source: 'PR.created_at'}];
          const issues = [];
          const batches = pr.runs.map(run => {
            const url = runEvidence(pr.repository, run.id);
            const status = {passed: 'success', failed: 'failure', pending: 'running',
              cancelled: 'cancelled', skipped: 'skipped'}[run.outcome ?? run.status] || 'incomplete';
            const e2e = run.end_ms != null && run.start_ms != null && run.end_ms >= run.start_ms
              ? run.end_ms - run.start_ms : null;
            const children = run.jobs.map((job, ordinal) => {
              const name = job.display_name || job.name;
              const label = (name || '').toLowerCase();
              const kind = /x86|amd64/.test(label) ? 'x86' :
                /aarch64|arm64/.test(label) ? 'arm' : /(^|[-_ ])dt($|[-_ ])/.test(label) ? 'dt' : 'other';
              const group = /^build[-_]/.test(label) ? 'build'
                : /^ut[-_ ]/.test(label) ? 'ut'
                : /(^it[-_ ]|[-_ ]it$)/.test(label) ? 'it' : null;
              const displayStatus = {COMPLETED:'success', FAILED:'failure', CANCELED:'cancelled',
                IGNORED:'skipped', SKIPPED:'skipped', PENDING:'running', RUNNING:'running'}[job.status] || 'incomplete';
              return {kind, group, name, displayStatus, number: ordinal + 1, url: url + '#' + encodeURIComponent(job.id),
                result: {COMPLETED: 'SUCCESS', FAILED: 'FAILURE'}[job.status] || job.status,
                queue_ms: job.queue_ms, duration_ms: job.duration_ms,
                total_ms: job.queue_ms == null || job.duration_ms == null ? null : job.queue_ms + job.duration_ms,
                start_ms: job.start_ms, end_ms: job.end_ms, association_valid: !!run.sha,
                building: job.status === 'PENDING' || job.status === 'RUNNING'};
            });
            const retest = run.event === 'Note';
            if (retest) events.push({id: run.id, kind: 'retest', time_ms: run.start_ms, sha: run.sha});
            const unresolved = run.status === 'unassociated' || run.status === 'unverified';
            const reasons = unresolved ? [run.status === 'unassociated' ? '运行版本未核实' : '必需检查未核实'] : [];
            issues.push(...reasons);
            return {run_id: run.id, number: run.number ?? run.id.slice(0, 8), url, status,
              eligible: ['passed','failed'].includes(run.status) && ['success','failure'].includes(status) && e2e != null,
              event_id: retest ? run.id : null, event_type: retest ? 'retest' : 'merge_request', sha: run.sha,
              start_ms: run.start_ms, end_ms: run.end_ms, e2e_ms: e2e, request_ms: null,
              cancelled: status === 'cancelled', trigger: {url, displayStatus: status, start_ms: run.start_ms, end_ms: run.end_ms,
                result: status === 'success' ? 'SUCCESS' : status === 'failure' ? 'FAILURE' : null},
              children, issues: reasons};
          });
          return {...pr, state: pr.merged_ms ? 'merged' : pr.state === 'opened' ? 'open' : pr.state,
            events, batches, issues: [...new Set(issues)]};
        }),
      };
    }
    return {index, snapshots};
  }

  function validSnapshot(snapshot, expected) {
    if (snapshot?.project_id !== 'ubs' || snapshot.collector !== 'gitcode-actions-v1'
        || !Array.isArray(snapshot.errors) || snapshot.errors.length
        || !Number.isFinite(Date.parse(snapshot.collected_at))) return false;
    const start = Date.parse(snapshot.window?.start_at);
    const end = Date.parse(snapshot.window?.end_at);
    if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) return false;
    const repos = Object.entries(snapshot.repositories || {});
    if (expected && (expected.length !== repos.length || expected.some(entry =>
      !Object.hasOwn(snapshot.repositories || {}, 'gitcode:' + entry.repository)))) return false;
    return repos.length > 0 && repos.every(([id, repo]) =>
      'gitcode:' + repo?.meta?.repository === id &&
      repo.meta.profile === 'ubs-actions-first-feedback-v1' &&
      repo.meta.start_ms === start && repo.meta.end_ms === end &&
      Array.isArray(repo.prs) && repo.prs.length === repo.meta.expected_prs &&
      repo.prs.length === repo.meta.collected_prs &&
      repo.prs.every(pr => pr?.repository === repo.meta.repository && pr.feedback &&
        Array.isArray(pr.runs) && pr.runs.every(run => Array.isArray(run?.jobs) &&
          run.id != null && (run.number != null || typeof run.id === 'string'))));
  }

  function overviewOf(index) {
    const overview = index.actions_overview;
    return typeof overview?.snapshot_id === 'string' && /^[a-f0-9]{64}$/.test(overview.snapshot_id)
      && validSnapshot(overview, index.repositories) ? overview : null;
  }

  function sameSnapshot(overview, full) {
    return overview.snapshot_id === full.snapshot_id && overview.collected_at === full.collected_at
      && overview.window.start_at === full.window.start_at && overview.window.end_at === full.window.end_at;
  }

  function shardPath(index, entry) {
    if (!/^[A-Za-z0-9][A-Za-z0-9._-]*$/.test(entry?.name ?? '') ||
        typeof entry.repository !== 'string' || entry.repository.split('/').at(-1) !== entry.name) return null;
    const expected = `repos/actions/${entry.name}.json`;
    return index.actions_shards?.['gitcode:' + entry.repository] === expected ? expected : null;
  }

  function validShard(shard, overview, entry) {
    const id = 'gitcode:' + entry.repository;
    const expected = overview?.repositories?.[id]?.prs;
    if (!Array.isArray(expected) || !validSnapshot(shard, [entry]) || !sameSnapshot(overview, shard)) return false;
    const observed = shard.repositories[id].prs;
    return observed.length === expected.length && observed.every((pr, i) => pr.number === expected[i].number);
  }

  const api = {validSnapshot, project, overviewOf, sameSnapshot, shardPath, validShard};
  if (typeof module !== 'undefined') module.exports = api;
  else root.UBSActions = api;
})(typeof window !== 'undefined' ? window : globalThis);

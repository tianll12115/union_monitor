(function (root) {
  const metrics = typeof module !== 'undefined' ? require('./core.js') : root.Metrics;

  function summarize(prs) {
    const values = prs.map(pr => pr.feedback);
    const feedback = metrics.statsWithP50(values.map(value => value.feedback_ms));
    return {
      feedback,
      firstPass: metrics.statsWithP50(values.map(value => value.pass_ms)),
      coverage: prs.length ? feedback.n / prs.length : null,
      withoutFeedback: prs.length - feedback.n,
      firstFeedbackPassRate: feedback.n
        ? values.filter(value => value.feedback_status === 'passed').length / feedback.n : null,
      rerunRate: prs.length ? values.filter(value => value.rerun).length / prs.length : null,
    };
  }

  function runEvidence(repository, runId) {
    const slug = repository.split('/').map(encodeURIComponent).join('/');
    return 'https://api.gitcode.com/api/v8/repos/' + slug + '/actions/runs/' + encodeURIComponent(runId);
  }

  function evidenceRows(prs) {
    const columns = [
      '仓库', 'PR', 'PR 链接', '目标分支', '创建时间戳 ms', '首次反馈 ms', '首次反馈结果',
      '首次反馈运行 ID', '首次通过 ms', '重跑', '运行 ID', '运行证据', '尝试', '工作流', '事件',
      '运行状态', 'Job ID', 'Job 执行 ID', 'Job 名称', 'Job 状态', '排队 ms', '执行 ms',
    ];
    const rows = [columns];
    for (const pr of prs) {
      const f = pr.feedback;
      for (const run of pr.runs.length ? pr.runs : [{jobs: []}]) {
        for (const job of run.jobs.length ? run.jobs : [{}]) {
          rows.push([
            pr.repository, pr.number, pr.url, pr.base_branch, pr.created_ms, f.feedback_ms,
            f.feedback_status, f.feedback_run_id, f.pass_ms, f.rerun, run.id,
            run.id ? runEvidence(pr.repository, run.id) : null, run.attempt,
            run.workflow, run.event, run.status, job.id, job.execution_id, job.name,
            job.status, job.queue_ms, job.duration_ms,
          ]);
        }
      }
    }
    return rows;
  }

  function markup(prs, repositories, selected, {date, minute, esc}) {
    const stats = summarize(prs);
    const percentage = n => n == null ? '—' : (n * 100).toFixed(1) + '%';
    const labels = {passed: '通过', failed: '失败', pending: '未结束', cancelled: '取消',
      skipped: '跳过', unassociated: '版本未核实', unverified: '必需检查未核实'};
    const options = [''].concat(repositories).map(repo =>
      '<option value="' + esc(repo) + '"' + (repo === selected ? ' selected' : '') + '>' +
      esc(repo || '全部仓库') + '</option>').join('');
    const statuses = new Map();
    for (const pr of prs) {
      for (const run of pr.runs) statuses.set(run.status, (statuses.get(run.status) || 0) + 1);
    }
    const statusLine = ['passed', 'failed', 'pending', 'cancelled', 'skipped', 'unassociated', 'unverified']
      .map(status => labels[status] + ' ' + (statuses.get(status) || 0)).join(' · ');
    const cards = [
      ['首次门禁反馈 P90', minute(stats.feedback.p90) + ' 分钟'],
      ['首次门禁反馈 P50', minute(stats.feedback.p50) + ' 分钟'],
      ['首次通过 P90', minute(stats.firstPass.p90) + ' 分钟'],
      ['首次反馈通过率', percentage(stats.firstFeedbackPassRate)],
      ['重跑率', percentage(stats.rerunRate)],
      ['反馈覆盖率', percentage(stats.coverage) + ' · ' + stats.feedback.n + '/' + prs.length],
      ['尚无明确反馈', stats.withoutFeedback + ' 个 PR'],
    ];
    const kpis = cards.map(([label, value]) =>
      '<article class="panel"><h3>' + label + '</h3><p class="metric-value">' + value + '</p></article>').join('');
    const rows = prs.map(pr => {
      const repo = pr.repository.split('/').map(encodeURIComponent).join('/');
      const url = 'https://gitcode.com/' + repo + '/pull/' + encodeURIComponent(pr.number);
      const runs = pr.runs.map(run => '<li><strong>' + esc(run.workflow || '') + '</strong> ' +
        '<a href="' + runEvidence(pr.repository, run.id) + '">' + esc(run.id) + '</a> · ' +
        esc(labels[run.status] || run.status) +
        '<ul>' + run.jobs.map(job => '<li>' + esc(job.name) + ' · ' + esc(job.status) +
          ' · 排队 ' + minute(job.queue_ms) + ' 分钟 · 执行 ' + minute(job.duration_ms) + ' 分钟</li>').join('') +
        '</ul></li>').join('');
      return '<tr><td><a href="' + url + '">#' + esc(pr.number) + ' ' + esc(pr.title) + '</a>' +
        '<small>' + esc(pr.repository) + ' · ' + esc(pr.base_branch) + '</small></td><td>' +
        date(pr.created_ms) + '</td><td>' + minute(pr.feedback.feedback_ms) + '</td><td>' +
        (labels[pr.feedback.feedback_status] || '—') + '</td><td>' + minute(pr.feedback.pass_ms) +
        '</td><td>' + (runs ? '<details><summary>Actions 运行 · ' + pr.runs.length + '</summary><ul>' +
          runs + '</ul></details>' : '—') + '</td></tr>';
    }).join('');
    const days = new Map();
    for (const pr of prs) {
      const day = date(pr.created_ms, true);
      if (!days.has(day)) days.set(day, []);
      days.get(day).push(pr);
    }
    const trend = [...days.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([day, entries]) => {
      const summary = summarize(entries);
      return '<tr><td>' + esc(day) + '</td><td>' + minute(summary.feedback.p90) +
        '</td><td>' + minute(summary.feedback.p50) + '</td><td>' +
        summary.feedback.n + '/' + entries.length + '</td></tr>';
    }).join('');
    const trendTable = trend ? '<article class="panel"><h2>首次反馈趋势</h2><div class="table-scroll">' +
      '<table><thead><tr><th>PR 创建日</th><th>P90（分钟）</th><th>P50（分钟）</th><th>有效 / 总数</th>' +
      '</tr></thead><tbody>' + trend + '</tbody></table></div></article>' : '';
    return '<div class="kpi-grid">' + kpis + '</div><p class="coverage">' + statusLine + '</p>' + trendTable + '<article class="panel">' +
      '<div class="panel-head"><h2>PR 门禁反馈</h2><div class="table-actions">' +
      '<label>仓库 <select data-actions-repository>' + options + '</select></label>' +
      '<button class="button" data-actions-export>导出 CSV</button></div></div>' +
      '<div class="table-scroll"><table><thead><tr><th>PR</th><th>创建时间</th><th>首次反馈（分钟）</th>' +
      '<th>反馈结果</th><th>首次通过（分钟）</th><th>运行证据</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="6">当前范围内没有 PR</td></tr>') + '</tbody></table></div></article>';
  }

  function validSnapshot(snapshot) {
    if (snapshot?.project_id !== 'ubs' || snapshot.collector !== 'gitcode-actions-v1'
        || !Array.isArray(snapshot.errors) || snapshot.errors.length
        || !Number.isFinite(Date.parse(snapshot.collected_at))) return false;
    const start = Date.parse(snapshot.window?.start_at);
    const end = Date.parse(snapshot.window?.end_at);
    if (!Number.isFinite(start) || !Number.isFinite(end) || start >= end) return false;
    const repos = Object.entries(snapshot.repositories || {});
    return repos.length > 0 && repos.every(([id, repo]) =>
      'gitcode:' + repo.meta?.repository === id &&
      repo.meta.profile === 'ubs-actions-first-feedback-v1' &&
      repo.meta.start_ms === start && repo.meta.end_ms === end &&
      Array.isArray(repo.prs) && repo.prs.length === repo.meta.expected_prs &&
      repo.prs.length === repo.meta.collected_prs &&
      repo.prs.every(pr => pr.repository === repo.meta.repository && pr.feedback &&
        Array.isArray(pr.runs) && pr.runs.every(run => Array.isArray(run.jobs))));
  }

  const api = {summarize, evidenceRows, markup, validSnapshot};
  if (typeof module !== 'undefined') module.exports = api;
  else root.UBSActions = api;
})(typeof window !== 'undefined' ? window : globalThis);

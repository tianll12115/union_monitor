/* Unified time and unit display (P-009).

   Lists, KPIs, charts and timelines share one duration unit: minutes with two
   decimals. Formatting only affects presentation — it never mutates the
   numeric input used for computation. Values in milliseconds. */
(function (root) {
  const MIN = 60000;
  const numberFormats = [0, 1, 2, 3].map(digits => new Intl.NumberFormat('zh-CN', {
    minimumFractionDigits: digits, maximumFractionDigits: digits,
  }));
  const dateFields = { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit' };
  const dayFormat = new Intl.DateTimeFormat('sv-SE', dateFields);
  const timestampFormat = new Intl.DateTimeFormat('sv-SE', {
    ...dateFields, hour: '2-digit', minute: '2-digit', second: '2-digit',
  });

  function number(value, digits = 2) {
    return value == null ? '—' : numberFormats[digits].format(Number(value));
  }

  function shanghaiDate(ms, short = false) {
    if (!ms) return '—';
    const date = new Date(ms);
    if (!Number.isFinite(+date)) return 'Invalid Date';
    return (short ? dayFormat : timestampFormat).format(date);
  }

  /* Complete terminal or real zero vs. unknown vs. small non-zero. */
  function minutes(ms) {
    if (ms == null || !Number.isFinite(ms) || ms < 0) return '—';
    if (ms === 0) return '0.00 min';
    if (ms < MIN * 0.01) return '<0.01 min';
    return (ms / MIN).toFixed(2) + ' min';
  }

  /* Value-only minute form shared by the public list/detail renderers: the
     same zero/unknown/small/extreme rules as `minutes`, without the unit
     suffix (the surrounding cell adds its own unit label). */
  function minutesValue(ms) {
    if (ms == null || !Number.isFinite(ms) || ms < 0) return '—';
    if (ms === 0) return '0.00';
    if (ms < MIN * 0.01) return '<0.01';
    return number(ms / MIN);
  }

  /* Unknown with the reason attached, never drawn as a zero point. */
  function missing(reason) {
    return '— · ' + (reason || '缺值');
  }

  function withReason(ms, reason) {
    return ms == null || !Number.isFinite(ms) || ms < 0 ? missing(reason) : minutes(ms);
  }

  /* Observed (running/cancelled without a terminal duration) is not a
     terminal time; it carries the "截至" marker and never fakes completion. */
  function observed(ms, asOfText) {
    return '已观测 ' + minutes(ms) + (asOfText ? ' · 截至 ' + asOfText : '');
  }

  /* Approximate origin values keep their approximation marker. */
  function approximate(ms) {
    return minutes(ms) + ' · 起点近似';
  }

  /* Detail/accessible exact value in seconds or milliseconds. */
  function exact(ms) {
    if (ms == null || !Number.isFinite(ms)) return '—';
    if (ms < 1000) return ms.toFixed(0) + ' ms';
    return (ms / 1000).toFixed(3) + ' s';
  }

  /* Self-expressive quantile, still not an SLA claim, small samples flagged. */
  function p90(ms, n) {
    return 'P90 ' + minutes(ms) + ' · n=' + n + (n <= 1 ? ' · 样本不足' : '');
  }

  const api = { minutes, minutesValue, missing, withReason, observed, approximate, exact, p90, number, shanghaiDate };
  if (typeof module !== 'undefined') module.exports = api;
  else root.Units = api;
})(typeof window !== 'undefined' ? window : globalThis);

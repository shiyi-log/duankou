import { createSnapshotPoller } from './scan-poller.js';

const KINDS = {
  vm: '虚拟机', container: 'Docker 容器', compose: 'Compose 项目',
  volume: 'Docker 卷', disk: '虚拟盘', directory: '目录',
};
const PROVIDERS = {
  orbstack: 'OrbStack', lima: 'Lima', colima: 'Colima', docker: 'Docker',
  hdiutil: 'macOS 磁盘映像', filesystem: '本机目录', manual: '手工登记',
};
const SIGNALS = {
  running: '运行', mount: '挂载', attachment: '附加至运行中的虚拟机',
  container: '容器运行', process: '进程运行', filesystem: '文件变化', file: '文件变化',
  created: '新增文件', modified: '修改文件', renamed: '移动文件', observed: '确认活跃',
};
const WATCH_STATES = {
  watching: '正在观察文件变化', pending: '正在准备观察',
  directory_unavailable: '目录无法访问', watch_unavailable: '无法观察文件变化',
};
const CATEGORIES = {
  main: '主项目', worktree: 'Git 工作树', copy: '项目副本', test: '测试环境', build: '构建目录',
  dependency: '依赖目录', data: '数据目录', backup: '备份目录', temporary: '临时目录', other: '未分类',
};
const DIRECTORY_STATES = {
  ok: '路径正常', missing: '路径不存在', moved: '可能已移动', replaced: '原路径已被替换',
  inaccessible: '无法访问', unmounted: '磁盘未挂载', unknown: '路径待确认',
};
const BATCH_LIMIT = 100;
const isCandidate = (item) => item.kind === 'directory' && !item.id && !item.archived;
const hasPathIssue = (item) => item.kind === 'directory' && Boolean(item.directory_status)
  && !['ok', 'unknown'].includes(item.directory_status);
const COMMON_STATES = { active: '活跃', inactive: '未活跃', unknown: '待确认' };
const PAGE_SIZE = 40;
const USAGE_API = '/api/resources/directories/usage';
const SIZE_UNITS = ['B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', hour12: false,
});

export function durationText(seconds) {
  if (typeof seconds !== 'number' || !Number.isFinite(seconds) || seconds < 0) return '—';
  const total = Math.floor(seconds);
  if (total < 60) return `${total} 秒`;
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor(total / 60) % 60;
  if (!hours) return `${minutes} 分钟`;
  return minutes ? `${hours} 小时 ${minutes} 分钟` : `${hours} 小时`;
}

function timeText(seconds) {
  return typeof seconds === 'number' && Number.isFinite(seconds) ? dateFormat.format(seconds * 1000) : '—';
}

export function usageBytes(value) {
  if (!Number.isFinite(value) || value < 0) return '—';
  let index = 0;
  while (value >= 1024 && index < SIZE_UNITS.length - 1) {
    value /= 1024;
    index += 1;
  }
  return `${Number(value.toFixed(2))} ${SIZE_UNITS[index]}`;
}

export function usageChange(value) {
  if (!Number.isFinite(value)) return '—';
  return (value > 0 ? '+' : value < 0 ? '−' : '') + usageBytes(Math.abs(value));
}

function directoryUsage(item, usageById) {
  return item.kind === 'directory' && item.id && !item.archived ? usageById?.[item.id] : null;
}

export function sortDirectories(items, usageById, order) {
  if (!['size-desc', 'size-asc', 'change-desc', 'change-asc'].includes(order)) return items;
  const field = order.startsWith('size') ? 'bytes' : 'change_7d';
  const direction = order.endsWith('desc') ? -1 : 1;
  function value(item) {
    const usage = directoryUsage(item, usageById);
    return usage?.status === 'ok' && Number.isFinite(usage[field]) ? usage[field] : null;
  }
  return [...items].sort((a, b) => {
    const left = value(a);
    const right = value(b);
    if (left === null || right === null) return Number(left === null) - Number(right === null);
    return direction * (left - right);
  });
}

// 以本机自然日对齐样本，保留缺测日期。夏令时切换时一天可能不是 24 小时。
export function usageDays(trend = [], today = new Date()) {
  const date = new Date(today);
  date.setHours(0, 0, 0, 0);
  date.setDate(date.getDate() - 29);
  const samples = new Map();
  for (const sample of trend) {
    if (!Number.isFinite(sample.at) || !Number.isFinite(sample.bytes) || sample.bytes < 0) continue;
    const day = new Date(sample.at * 1000).setHours(0, 0, 0, 0);
    if (!samples.has(day) || sample.at > samples.get(day).at) samples.set(day, sample);
  }
  return Array.from({ length: 30 }, () => {
    const entry = { label: `${date.getMonth() + 1}/${date.getDate()}`, sample: samples.get(date.getTime()) };
    date.setDate(date.getDate() + 1);
    return entry;
  });
}

function stateLabel(item) {
  if (item.archived) return '已归档';
  return COMMON_STATES[item.state] || COMMON_STATES.unknown;
}

function signalText(source) {
  return SIGNALS[source] || '活跃记录';
}

function displayPath(resource) {
  return resource.path || resource.location || '';
}

function signalLabels(resource) {
  return [...new Set((resource.signals || []).map(signalText))];
}

export function filterResources(items, { scope, kind, project, state, search, category, directoryStatus }, projectNames = new Map()) {
  const query = search?.trim().toLowerCase();
  return items.filter((item) => {
    if (scope === 'archived' ? !item.archived : item.archived) return false;
    if ((scope === 'registered' && !item.id) || (scope === 'discovered' && item.id)) return false;
    if ((kind && item.kind !== kind) || (state && (item.state || 'unknown') !== state)) return false;
    if ((category || directoryStatus) && item.kind !== 'directory') return false;
    if (category && category !== (item.category || 'other')) return false;
    if (directoryStatus === 'issues' ? !hasPathIssue(item)
      : directoryStatus && directoryStatus !== (item.directory_status || 'unknown')) return false;
    const owners = item.project_ids || [];
    if (project === '__unassigned__' ? owners.length : project && !owners.includes(project)) return false;
    if (!query) return true;
    const subject = [item.name, displayPath(item), item.provider, item.main_path, item.moved_to, ...(item.markers || []),
      ...[...owners, ...(item.suggested_project_ids || [])].map((id) => projectNames.get(id))];
    return subject.some((value) => value && String(value).toLowerCase().includes(query));
  });
}

export function activityQuery(from, to, cursor) {
  const parameters = new URLSearchParams();
  const dateStart = from ? new Date(`${from}T00:00:00`) : null;
  const dateEnd = to ? new Date(`${to}T00:00:00`) : null;
  if ((dateStart && !Number.isFinite(dateStart.getTime())) || (dateEnd && !Number.isFinite(dateEnd.getTime()))) {
    throw new Error('请选择有效日期');
  }
  if (dateStart && dateEnd && dateStart > dateEnd) throw new Error('起始日不能晚于结束日');
  if (dateStart) parameters.set('from', dateStart.getTime() / 1000);
  if (dateEnd) {
    dateEnd.setDate(dateEnd.getDate() + 1);
    parameters.set('to', dateEnd.getTime() / 1000);
  }
  if (cursor) parameters.set('cursor', cursor);
  return parameters.toString();
}

export function resourcePayload({ name, kind, path, category, linkedVmId, owners, existing, detected }) {
  const changes = { name: name.trim(), project_ids: [...owners] };
  if (kind === 'directory' && category) changes.category = category;
  if (existing) {
    const selected = linkedVmId || null;
    if (kind === 'disk' && selected !== (existing.linked_vm_id || null)) changes.linked_vm_id = selected;
    return changes;
  }
  if (detected) {
    return { ...changes, kind, provider: detected.provider, native_key: detected.native_key,
      ...(kind === 'disk' && linkedVmId ? { linked_vm_id: linkedVmId } : {}) };
  }
  const resource = { ...changes, kind, provider: kind === 'directory' ? 'filesystem' : 'manual' };
  if (kind === 'directory' || (kind === 'disk' && path.trim())) resource.path = path.trim();
  if (kind === 'disk' && linkedVmId) resource.linked_vm_id = linkedVmId;
  return resource;
}

export function directoryBatchPayload(action, items) {
  if (!['register', 'ignore', 'unignore'].includes(action)) throw new Error('未知的目录操作');
  if (!items.length || items.length > BATCH_LIMIT) throw new Error(`每次请选择 1 至 ${BATCH_LIMIT} 个目录`);
  return {
    action,
    items: items.map((item) => {
      if (action === 'unignore') return { path: item };
      if (action === 'ignore') return { native_key: item.native_key };
      return {
        native_key: item.native_key, category: item.category || 'other',
        project_ids: [...(item.suggested_project_ids || [])],
      };
    }),
  };
}

export function parseDirectoryRoots(text) {
  const roots = [...new Set(text.split('\n').map((line) => line.trim()).filter(Boolean))];
  if (roots.length > 32) throw new Error('最多可设置 32 个扫描路径');
  if (roots.some((path) => !path.startsWith('/'))) throw new Error('请填写以 / 开头的绝对路径，每行一个');
  return roots;
}

async function request(url, method = 'GET', body = undefined) {
  const response = await fetch(url, {
    method,
    ...(body !== undefined ? { headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) } : {}),
  });
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(data?.error || `本机服务返回 ${response.status}`);
  return data;
}

function mountWorkspace(document) {
  const $ = (id) => document.getElementById(id);
  const el = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const append = (parent, tag, text, className) => {
    const node = el(tag, text, className);
    parent.append(node);
    return node;
  };
  const listen = (id, type, callback) => $(id).addEventListener(type, callback);
  const controls = [...document.querySelectorAll('[data-resource-scope]')];
  const view = {
    resources: [], archived: [], projects: [], scope: 'registered', page: 0, loaded: false,
    loadedArchive: false, listError: '', projectError: '', scan: {}, archiveError: '',
    editor: null, detail: null, history: { requestId: 0, next: null, from: '', to: '' },
    settings: null, selected: new Set(), pageCandidates: [], batch: null,
    usage: null, usageError: '', requestingUsage: false, usageGraph: '',
  };

  function setMessage(id, value = '', isError = false) {
    const node = $(id);
    node.textContent = value;
    node.hidden = !value;
    node.classList.toggle('is-error', isError);
  }

  function feedback(message, error = false) {
    setMessage('resource-feedback', message, error);
  }

  function option(value, title) {
    const node = el('option', title);
    node.value = value;
    return node;
  }

  for (const [value, label] of Object.entries(CATEGORIES)) {
    $('resource-category').append(option(value, label));
    $('filter-directory-category').append(option(value, label));
  }
  for (const [value, label] of Object.entries(DIRECTORY_STATES)) {
    $('filter-directory-status').append(option(value, label));
  }

  function ownersText(ids = []) {
    const byId = new Map(view.projects.map((item) => [item.id, item]));
    return ids.map((id) => byId.get(id)?.name || '已移除项目');
  }

  function renderProjectFilter() {
    const filter = $('filter-resource-project');
    const value = filter.value;
    filter.replaceChildren(option('', '全部项目'), option('__unassigned__', '未分配'),
      ...view.projects.map((item) => option(item.id, item.archived ? `${item.name}（已归档）` : item.name)));
    filter.value = [...filter.options].some((item) => item.value === value) ? value : '';
  }

  function renderUsage() {
    const { volume, summary, scan } = view.usage || {};
    const scanning = view.requestingUsage || scan?.scanning;
    const empty = view.loaded && !view.listError && !view.resources.some((r) => r.kind === 'directory' && r.id);
    $('scan-usage').disabled = Boolean(scanning || empty);
    $('scan-usage').textContent = scanning ? '统计中…' : '刷新统计';
    $('usage-status').textContent = scanning ? (summary ? '后台统计中，保留上次结果' : '正在统计已登记目录')
      : empty ? '暂未登记目录' : summary ? `上次统计 ${timeText(summary.measured_at)}` : '暂无统计';
    const capacity = $('usage-capacity');
    capacity.hidden = !volume?.total_bytes;
    if (volume?.total_bytes) {
      capacity.max = volume.total_bytes;
      capacity.value = volume.used_bytes;
    }
    $('usage-free').textContent = volume ? `${usageBytes(volume.free_bytes)} 可用` : '—';
    $('usage-volume').textContent = volume
      ? `已用 ${usageBytes(volume.used_bytes)}，共 ${usageBytes(volume.total_bytes)}` : '卷信息暂不可用';
    $('usage-total').textContent = usageBytes(summary?.bytes);
    $('usage-coverage').textContent = summary
      ? `已统计 ${summary.measured_count} / ${summary.total_count} 个目录` : '等待目录统计';
    $('usage-delta').textContent = usageChange(summary?.change_7d);
    $('usage-baseline').textContent = summary?.baseline_at ? `对比 ${timeText(summary.baseline_at)}`
      : summary?.bytes == null ? '尚无有效统计' : '尚无同一范围的 7 天可比历史';
    setMessage('usage-error', view.usageError || scan?.error || summary?.error || '');
  }

  function renderUsageDetail(item) {
    const visible = item.kind === 'directory' && !item.archived;
    $('usage-detail').hidden = !visible;
    if (!visible) return;
    const usage = directoryUsage(item, view.usage?.items);
    $('usage-detail-info').textContent = !usage ? view.usageError || '暂无占用记录。'
      : usage.status !== 'ok' ? usage.error || '未取得本次完整统计。'
        : [`占用 ${usageBytes(usage.bytes)}`, `统计于 ${timeText(usage.measured_at)}`,
          usage.deferred || usage.retry_after_limit ? '本轮未完成，显示上次完整统计' : '',
          usage.baseline_at ? `较 ${timeText(usage.baseline_at)} 变化 ${usageChange(usage.change_7d)}` : '尚无 7 天可比历史'].join(' · ');
    const days = usageDays(usage?.trend);
    // 定时刷新资源状态时保留用户在图中选中的日期和键盘焦点。
    const signature = JSON.stringify([item.id, days]);
    if (signature === view.usageGraph) return;
    view.usageGraph = signature;
    const samples = days.filter((day) => day.sample);
    $('usage-figure').hidden = !samples.length;
    if (!samples.length) return;
    const max = Math.max(1, ...samples.map((day) => day.sample.bytes));
    $('usage-start').textContent = days[0].label;
    $('usage-end').textContent = days[days.length - 1].label;
    const bars = $('usage-bars');
    const select = (button) => {
      bars.querySelector('[aria-pressed="true"]')?.setAttribute('aria-pressed', 'false');
      button.setAttribute('aria-pressed', 'true');
      $('usage-reading').textContent = button.title;
    };
    bars.replaceChildren(...days.map(({ sample }) => {
      if (!sample) return el('span');
      const button = el('button');
      button.type = 'button';
      button.title = `${timeText(sample.at)} · ${usageBytes(sample.bytes)}`;
      button.setAttribute('aria-label', button.title);
      button.setAttribute('aria-pressed', 'false');
      append(button, 'span').style.height = `${100 * sample.bytes / max}%`;
      for (const event of ['focus', 'click', 'pointerenter']) button.addEventListener(event, () => select(button));
      return button;
    }));
    const buttons = bars.querySelectorAll('button');
    select(buttons[buttons.length - 1]);
  }

  function renderResourceRow(item, showUsage) {
    const row = el('tr');
    const first = append(row, 'td');
    if (isCandidate(item)) {
      const checkbox = append(first, 'input', null, 'directory-checkbox');
      checkbox.type = 'checkbox';
      checkbox.setAttribute('aria-label', `选择目录 ${item.path}`);
      checkbox.dataset.resourceKey = 'select-' + item.native_key;
      checkbox.checked = view.selected.has(item.native_key);
      checkbox.addEventListener('change', () => {
        if (checkbox.checked) view.selected.add(item.native_key);
        else view.selected.delete(item.native_key);
        renderSelection();
      });
    }
    const identity = append(first, 'div', null, 'resource-identity');
    append(identity, 'strong', item.name);
    const source = PROVIDERS[item.provider] || item.provider;
    const type = KINDS[item.kind] || item.kind;
    const description = item.kind === 'directory' ? CATEGORIES[item.category] || CATEGORIES.other : source;
    append(identity, 'small', description ? `${type} · ${description}` : type);
    if (displayPath(item)) append(identity, 'small', displayPath(item), 'resource-path');
    if (item.main_path && item.main_path !== item.path) append(identity, 'small', `主仓库  ${item.main_path}`);
    if (hasPathIssue(item)) {
      const hint = item.moved_to ? `，请核对 ${item.moved_to}` : '';
      append(identity, 'small', DIRECTORY_STATES[item.directory_status] + hint, 'directory-problem');
    }
    const ownerCell = append(row, 'td');
    ownerCell.dataset.label = '项目归属';
    const owners = append(ownerCell, 'div', null, 'project-tags');
    for (const name of ownersText(item.project_ids)) append(owners, 'span', name, 'project-tag');
    if (isCandidate(item) && item.suggested_project_ids?.length) {
      append(owners, 'span', `建议归属  ${ownersText(item.suggested_project_ids).join('、')}`, 'resource-observation');
    }
    if (!owners.hasChildNodes()) append(owners, 'span', '未分配', 'resource-observation');
    if (showUsage) {
      const usage = directoryUsage(item, view.usage?.items);
      const size = !item.id ? '—' : !usage ? '暂无数据' : usage.status === 'ok' ? usageBytes(usage.bytes)
        : usage.status === 'partial' ? '不完整' : '不可用';
      const cell = append(row, 'td', size, 'resource-time');
      cell.dataset.label = '磁盘占用';
      if (usage) cell.title = usage.error || `统计于 ${timeText(usage.measured_at)}`;
      const change = usage?.status === 'ok' ? usageChange(usage.change_7d) : '—';
      append(row, 'td', change, 'resource-time').dataset.label = '7 天变化';
    }
    const state = append(row, 'td');
    state.dataset.label = '活跃状态';
    const flavor = COMMON_STATES[item.state] && !item.archived ? item.state : item.archived ? 'inactive' : 'unknown';
    append(state, 'span', stateLabel(item), `resource-status is-${flavor}`);
    const signals = signalLabels(item);
    if (signals.length && !item.archived) append(state, 'small', signals.join('、'), 'resource-observation');
    append(row, 'td', timeText(item.last_active_at), 'resource-time').dataset.label = '最近活跃';
    append(row, 'td', durationText(item.active_seconds_7d), 'resource-time').dataset.label = '近 7 天';
    const action = append(append(row, 'td', null, 'resource-row-action'), 'button',
      item.id ? '详情' : '登记', item.id ? 'text-button' : 'button button-subtle');
    action.type = 'button';
    action.dataset.resourceKey = item.id || JSON.stringify([item.kind, item.provider, item.native_key]);
    action.setAttribute('aria-label', `${item.id ? '查看' : '登记'} ${item.name}`);
    action.addEventListener('click', () => item.id ? openDetail(item) : openEditor(null, item));
    return row;
  }

  function renderSelection() {
    const count = view.selected.size;
    const current = view.pageCandidates.filter((item) => view.selected.has(item.native_key)).length;
    const toggle = $('select-page-directories');
    $('directory-selection').hidden = !view.pageCandidates.length && !count;
    toggle.disabled = !view.pageCandidates.length;
    toggle.checked = current > 0 && current === view.pageCandidates.length;
    toggle.indeterminate = current > 0 && !toggle.checked;
    const overLimit = count > BATCH_LIMIT;
    $('selection-count').textContent = `已选 ${count} 项` + (overLimit ? `，每批最多 ${BATCH_LIMIT} 项` : '');
    $('clear-selection').hidden = !count;
    $('ignore-directories').disabled = !count || overLimit || Boolean(view.listError);
    $('register-directories').disabled = $('ignore-directories').disabled || Boolean(view.projectError);
  }

  function renderResources() {
    const active = document.activeElement?.dataset.resourceKey;
    $('registered-count').textContent = view.loaded ? String(view.resources.filter((item) => item.id).length) : '';
    $('discovered-count').textContent = view.loaded ? String(view.resources.filter((item) => !item.id).length) : '';
    const chosen = view.scope === 'archived' ? view.archived : view.resources;
    const names = new Map(view.projects.map((item) => [item.id, item.name]));
    const kind = $('filter-resource-kind').value;
    const directories = kind === 'directory';
    const showUsage = directories && ['registered', 'all'].includes(view.scope);
    for (const id of ['usage-order-field', 'usage-size-heading', 'usage-change-heading']) $(id).hidden = !showUsage;
    $('directory-tools').hidden = !view.settings;
    $('directory-filters').hidden = !directories;
    $('pending-directories').textContent = view.scan.scanned_at && !view.scan.error
      ? view.resources.filter(isCandidate).length : '—';
    const issues = view.resources.filter((item) => item.id && hasPathIssue(item)).length;
    $('directory-issues').textContent = view.scan.scanned_at && !view.scan.error ? issues : '—';
    $('show-directory-issues').classList.toggle('directory-problem', issues > 0);
    const filtered = filterResources(chosen, {
      scope: view.scope,
      kind,
      category: directories && $('filter-directory-category').value,
      directoryStatus: directories && $('filter-directory-status').value,
      project: $('filter-resource-project').value,
      state: $('filter-resource-state').value,
      search: $('search-resources').value,
    }, names);
    const matches = showUsage ? sortDirectories(filtered, view.usage?.items, $('usage-order').value) : filtered;
    const totalPages = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
    view.page = Math.min(view.page, totalPages - 1);
    const start = view.page * PAGE_SIZE;
    const end = Math.min(start + PAGE_SIZE, matches.length);
    const page = matches.slice(start, end);
    const available = new Set(matches.filter(isCandidate).map((item) => item.native_key));
    for (const key of view.selected) if (!available.has(key)) view.selected.delete(key);
    view.pageCandidates = page.filter(isCandidate);
    renderSelection();
    const rows = $('resource-rows');
    rows.replaceChildren(...page.map((item) => renderResourceRow(item, showUsage)));
    if (active) [...rows.querySelectorAll('[data-resource-key]')].find((node) => node.dataset.resourceKey === active)?.focus({ preventScroll: true });
    const hasLoaded = view.scope === 'archived' ? view.loadedArchive : view.loaded;
    const failure = view.scope === 'archived' ? view.archiveError : view.listError;
    $('resource-empty').hidden = Boolean(matches.length);
    $('resource-empty').textContent = failure ? '无法读取资源，请刷新探测后重试。'
      : !hasLoaded ? '正在读取本机资源…'
        : view.scope === 'discovered' ? '当前筛选下没有待登记的资源。'
          : '当前筛选下没有资源。';
    $('result-count').textContent = totalPages > 1
      ? `显示 ${start + 1}–${end} 项，共 ${matches.length} 项` : `${matches.length} 项资源`;
    $('resource-pagination').hidden = totalPages <= 1;
    $('previous-resources').disabled = view.page === 0;
    $('next-resources').disabled = view.page >= totalPages - 1;
  }

  function renderScan(data) {
    const scan = data.scan || {};
    view.scan = scan;
    $('scan-summary').textContent = scan.scanning ? '正在探测本机资源'
      : scan.error ? '本轮探测未完成'
        : scan.scanned_at ? `最近探测 ${timeText(scan.scanned_at)}`
          : '等待首次资源探测';
    $('scan-resources').disabled = Boolean(scan.scanning);
    const sourceEntries = Object.entries(data.sources || {});
    $('resource-sources').replaceChildren(...(sourceEntries.length ? sourceEntries.map(([sourceId, info]) => {
      const item = el('li');
      const title = info.label || PROVIDERS[info.provider] || info.provider || sourceId;
      item.append(document.createTextNode(title + ' '));
      append(item, info.status === 'ok' ? 'span' : 'strong',
        info.status === 'ok' ? '正常' : info.error || '状态待确认');
      return item;
    }) : [el('li', '尚未收到探测结果')]));
  }

  async function loadWorkspace() {
    const readArchive = view.scope === 'archived';
    const requests = [
      request('/api/resources?scope=all'),
      request('/api/resource-projects'),
      request(USAGE_API),
    ];
    if (readArchive) requests.push(request('/api/resources?scope=archived'));
    const [resources, projects, usage, archived] = await Promise.allSettled(requests);
    if (usage.status === 'fulfilled' && usage.value?.scan) {
      view.usage = usage.value;
      view.usageError = '';
    } else {
      view.usageError = view.usage ? '无法读取磁盘统计，显示上次结果。' : '无法读取磁盘统计，正在重试。';
    }
    if (resources.status === 'fulfilled') {
      view.resources = resources.value.items || [];
      view.settings = resources.value.directory_settings;
      const source = resources.value.sources?.directories;
      setMessage('directory-warning', view.settings?.roots.length === 0 ? '目录自动发现已关闭，可在目录设置中添加扫描路径。'
        : source?.status === 'unknown' ? (source.error || '目录探测未完成，待登记列表可能不完整。') : '');
      view.loaded = true;
      view.listError = '';
      renderScan(resources.value);
    } else {
      view.listError = resources.reason.message;
      $('scan-summary').textContent = '无法连接资源接口，正在重试';
    }
    renderUsage();
    $('resource-service').classList.toggle('is-offline', Boolean(view.listError));
    $('resource-connection').textContent = view.listError ? '未连接' : '本机运行';
    if (projects.status === 'fulfilled') {
      view.projects = projects.value.items || [];
      view.projectError = '';
      renderProjectFilter();
    } else {
      view.projectError = projects.reason.message;
    }
    if (archived?.status === 'fulfilled') {
      view.archived = archived.value.items || [];
      view.loadedArchive = true;
      view.archiveError = '';
    } else if (archived?.status === 'rejected') {
      view.archiveError = archived.reason.message;
    }
    renderResources();
    if (view.detail && !view.detail.archived) {
      const fresh = view.resources.find((item) => item.id === view.detail.id);
      if (fresh) renderDetail(fresh);
    }
  }

  function changeScope(scope) {
    if (scope !== view.scope) view.selected.clear();
    view.scope = scope;
    view.page = 0;
    for (const node of controls) node.setAttribute('aria-pressed', String(node.dataset.resourceScope === scope));
    renderResources();
    if (scope === 'archived') void poller.refresh(loadWorkspace);
  }

  function renderEditorKind() {
    const editor = view.editor;
    const kind = $('resource-kind').value;
    const usesPath = kind === 'directory' || kind === 'disk';
    $('resource-location').hidden = !usesPath && !displayPath(editor.existing || editor.detected || {});
    $('resource-path').required = kind === 'directory' && !editor.existing && !editor.detected;
    $('resource-vm-field').hidden = kind !== 'disk';
    $('resource-category-field').hidden = kind !== 'directory';
    const selected = editor.existing?.linked_vm_id || editor.detected?.linked_vm_id || '';
    const vms = view.resources.filter((item) => item.id && item.kind === 'vm');
    const options = [option('', '暂不关联'), ...vms.map((item) => option(item.id, item.name))];
    if (selected && !vms.some((item) => item.id === selected)) {
      options.push(option(selected, '已归档或不可用的虚拟机'));
    }
    $('resource-vm').replaceChildren(...options);
    $('resource-vm').value = selected;
  }

  function renderOwnerCount() {
    $('selected-owners').textContent = `已选择 ${view.editor.owners.size} 个项目`;
  }

  function renderOwners() {
    const search = $('owner-search').value.toLowerCase().trim();
    const { owners, locked } = view.editor;
    const available = view.projects.filter((item) => (!item.archived || owners.has(item.id))
      && (!search || item.name.toLowerCase().includes(search)))
      .sort((a, b) => Number(owners.has(b.id)) - Number(owners.has(a.id)));
    const rows = available.map((item) => {
      const row = el('label', null, 'resource-owner-option');
      const input = append(row, 'input');
      input.type = 'checkbox';
      input.value = item.id;
      input.checked = owners.has(item.id);
      input.disabled = locked.has(item.id);
      input.addEventListener('change', () => {
        if (input.checked) owners.add(item.id);
        else owners.delete(item.id);
        renderOwnerCount();
      });
      append(row, 'strong', item.name);
      if (locked.has(item.id)) append(row, 'span', '来自端口登记');
      else if (item.archived) append(row, 'span', '已归档');
      else if (view.editor.detected?.suggested_project_ids?.includes(item.id)) append(row, 'span', '建议归属');
      return row;
    });
    $('owner-options').replaceChildren(...(rows.length ? rows
      : [el('p', view.projectError ? '无法读取项目列表' : search ? '没有匹配的项目' : '暂无可关联的项目', 'resource-owner-option')]));
    renderOwnerCount();
  }

  function openEditor(existing = null, detected = null) {
    const item = existing || detected || {};
    view.editor = {
      existing, detected, owners: new Set([...(item.project_ids || []), ...(detected?.suggested_project_ids || [])]),
      locked: new Set(item.port_project_ids || []),
    };
    $('editor-title').textContent = existing ? '修改登记' : '登记资源';
    $('resource-kind').value = item.kind || $('filter-resource-kind').value || 'vm';
    $('resource-kind').disabled = Boolean(existing || detected);
    $('resource-name').value = item.name || '';
    $('resource-path').value = displayPath(item);
    $('resource-path').readOnly = Boolean(existing || detected);
    $('resource-category').value = item.category || 'other';
    setMessage('directory-evidence', [
      item.markers?.join('、'), item.main_path && item.main_path !== item.path ? `主仓库  ${item.main_path}` : '',
      detected?.suggested_project_ids?.length ? '可在下方调整建议归属。' : '',
    ].filter(Boolean).join(' · '));
    $('owner-search').value = '';
    $('save-resource').textContent = existing ? '保存登记' : '确认登记';
    setMessage('editor-error');
    renderEditorKind();
    renderOwners();
    $('resource-editor').showModal();
  }

  function openProjectEditor() {
    $('resource-project-name').value = '';
    setMessage('resource-project-error');
    $('resource-project-editor').showModal();
  }

  function renderDetail(item) {
    view.detail = item;
    renderUsageDetail(item);
    $('resource-detail-title').textContent = item.name;
    const linked = item.linked_vm_id ? view.resources.find((candidate) => candidate.id === item.linked_vm_id) : null;
    const fields = [
      ['类型', KINDS[item.kind] || item.kind],
      ['项目归属', ownersText(item.project_ids).join('、') || '未分配'],
      ['活跃状态', [stateLabel(item), ...signalLabels(item)].join(' · ')],
      ['最近活跃', timeText(item.last_active_at)],
      ['近 7 天累计', durationText(item.active_seconds_7d)],
      ['最近观测', timeText(item.observed_at)],
    ];
    if (item.directory_watch) fields.push(['文件变化探测', WATCH_STATES[item.directory_watch] || '状态待确认']);
    if (item.linked_vm_id) fields.push(['关联虚拟机', linked?.name || '已归档或不可用的虚拟机']);
    if (displayPath(item)) fields.push(['本机路径', displayPath(item)]);
    if (item.kind === 'directory') {
      fields.push(['目录用途', CATEGORIES[item.category] || CATEGORIES.other],
        ['路径状态', DIRECTORY_STATES[item.directory_status] || DIRECTORY_STATES.unknown]);
      if (item.moved_to) fields.push(['可能的新路径', item.moved_to]);
      if (item.main_path && item.main_path !== item.path) fields.push(['主仓库', item.main_path]);
      if (item.markers?.length) fields.push(['识别依据', item.markers.join('、')]);
    }
    $('resource-detail-meta').replaceChildren(...fields.map(([label, value]) => {
      const field = el('div', null, ['本机路径', '可能的新路径', '主仓库'].includes(label) ? 'meta-path' : null);
      append(field, 'dt', label);
      append(field, 'dd', value);
      return field;
    }));
    $('resource-detail-actions').hidden = Boolean(item.archived);
  }

  function openDetail(item) {
    $('activity-from').value = '';
    $('activity-to').value = '';
    view.history.from = '';
    view.history.to = '';
    renderDetail(item);
    $('resource-detail').showModal();
    void loadActivity(false);
  }

  function historyRow(history) {
    const row = el('li', null, history.type === 'ownership' ? 'activity-item is-ownership' : 'activity-item');
    append(row, 'time', timeText(history.start_at));
    const entry = append(row, 'div');
    if (history.type === 'ownership') {
      const names = (projects) => projects?.map((project) => project.name || String(project)).join('、') || '未分配';
      append(entry, 'strong', '归属变更');
      append(entry, 'span', `${names(history.previous)} → ${names(history.current)}`);
    } else {
      append(entry, 'strong', signalText(history.source));
      const end = history.open ? '仍在记录' : timeText(history.end_at);
      append(entry, 'span', `结束 ${end}`);
    }
    return row;
  }

  async function loadActivity(appendPage) {
    const item = view.detail;
    if (!item || (appendPage && !view.history.next)) return;
    const requestId = ++view.history.requestId;
    const list = $('activity-rows');
    const button = $('more-activity');
    button.disabled = true;
    if (!appendPage) {
      list.replaceChildren();
      button.hidden = true;
      view.history.next = null;
    }
    try {
      const query = activityQuery(view.history.from, view.history.to, appendPage ? view.history.next : undefined);
      $('activity-status').textContent = '正在读取记录…';
      const result = await request(`/api/resources/${encodeURIComponent(item.id)}/activity?${query}`);
      if (requestId !== view.history.requestId) return;
      for (const entry of result.items || []) list.append(historyRow(entry));
      view.history.next = result.next_cursor;
      button.hidden = !result.next_cursor;
      $('activity-status').textContent = list.hasChildNodes() ? '' : '该日期范围暂无记录。';
    } catch (error) {
      if (requestId === view.history.requestId) $('activity-status').textContent = error.message;
    } finally {
      if (requestId === view.history.requestId) button.disabled = false;
    }
  }

  function submitForm(id, button, errors, action) {
    listen(id, 'submit', async (event) => {
      event.preventDefault();
      const submit = $(button);
      submit.disabled = true;
      setMessage(errors);
      try {
        await action();
      } catch (error) {
        setMessage(errors, error.message, true);
      } finally {
        submit.disabled = false;
      }
    });
  }

  function showDirectories(scope, status) {
    $('filter-resource-kind').value = 'directory';
    $('filter-resource-project').value = '';
    $('filter-resource-state').value = '';
    $('filter-directory-category').value = '';
    $('filter-directory-status').value = status;
    $('search-resources').value = '';
    changeScope(scope);
  }

  function reviewBatch(action) {
    const selected = view.resources.filter((item) => isCandidate(item) && view.selected.has(item.native_key));
    // 确认期间仍会刷新快照，提交时只发送已展示给用户的归属和用途。
    view.batch = directoryBatchPayload(action, selected);
    const register = action === 'register';
    const verb = register ? '登记' : '忽略';
    $('directory-confirm-title').textContent = `${verb} ${selected.length} 个目录？`;
    $('directory-confirm-note').textContent = register
      ? '请核对用途和项目归属。需要调整时，请取消并逐项登记。'
      : '这些路径将从待登记列表隐藏。可在目录设置中恢复，磁盘文件保持原样。';
    $('directory-confirm-list').replaceChildren(...selected.map((item, index) => {
      const row = el('li');
      append(row, 'code', item.path);
      if (register) {
        const { category, project_ids: ids } = view.batch.items[index];
        append(row, 'span', `${CATEGORIES[category]} · ${ownersText(ids).join('、') || '未分配'}`);
      }
      return row;
    }));
    $('directory-confirm-list').scrollTop = 0;
    $('confirm-directory-batch').textContent = `确认${verb}`;
    setMessage('directory-batch-error');
    $('directory-confirm').showModal();
  }

  function renderIgnored() {
    const ignored = view.settings.ignored;
    setMessage('ignored-feedback', ignored.length ? '' : '暂无忽略的路径。');
    $('ignored-list').replaceChildren(...ignored.map((path) => {
      const row = el('li');
      append(row, 'code', path);
      const button = append(row, 'button', '取消忽略', 'text-button');
      button.type = 'button';
      button.setAttribute('aria-label', `取消忽略 ${path}`);
      button.addEventListener('click', async () => {
        button.disabled = true;
        try {
          await request('/api/resources/directories/batch', 'POST', directoryBatchPayload('unignore', [path]));
          row.remove();
          setMessage('ignored-feedback', '已取消忽略。下次探测会重新检查扫描范围内的路径。');
          await poller.refresh(loadWorkspace);
        } catch (error) {
          setMessage('ignored-feedback', error.message, true);
          button.disabled = false;
        }
      });
      return row;
    }));
  }

  const poller = createSnapshotPoller(loadWorkspace, { intervalMs: 5000 });
  listen('show-usage', 'click', () => {
    $('usage-order').value = 'size-desc';
    showDirectories('registered', '');
    $('inventory-title').scrollIntoView({ block: 'start' });
  });
  listen('scan-usage', 'click', async () => {
    view.requestingUsage = true;
    renderUsage();
    try {
      await request(USAGE_API, 'POST', {});
      await poller.refresh(loadWorkspace);
    } catch {
      view.usageError = '未能刷新统计，请稍后重试。';
    } finally {
      view.requestingUsage = false;
      renderUsage();
    }
  });
  listen('show-pending-directories', 'click', () => showDirectories('discovered', ''));
  listen('show-directory-issues', 'click', () => showDirectories('registered', 'issues'));
  listen('select-page-directories', 'change', (event) => {
    for (const item of view.pageCandidates) {
      if (event.target.checked) view.selected.add(item.native_key);
      else view.selected.delete(item.native_key);
    }
    renderResources();
  });
  listen('clear-selection', 'click', () => {
    view.selected.clear();
    renderResources();
  });
  listen('register-directories', 'click', () => reviewBatch('register'));
  listen('ignore-directories', 'click', () => reviewBatch('ignore'));
  submitForm('directory-batch-form', 'confirm-directory-batch', 'directory-batch-error', async () => {
    const batch = view.batch;
    const result = await request('/api/resources/directories/batch', 'POST', batch);
    $('directory-confirm').close();
    view.selected.clear();
    feedback(`已${batch.action === 'register' ? '登记' : '忽略'} ${result.count} 个目录。`);
    await poller.refresh(loadWorkspace);
  });

  listen('open-directory-settings', 'click', () => {
    $('directory-roots').value = view.settings.roots.join('\n');
    setMessage('directory-settings-error');
    renderIgnored();
    $('directory-settings').showModal();
  });
  listen('default-directory-roots', 'click', () => {
    $('directory-roots').value = view.settings.default_roots.join('\n');
    setMessage('directory-settings-error');
    $('directory-roots').focus();
  });
  submitForm('directory-settings-form', 'save-directory-settings', 'directory-settings-error', async () => {
    const roots = parseDirectoryRoots($('directory-roots').value);
    const useDefaults = JSON.stringify(roots) === JSON.stringify(view.settings.default_roots);
    view.settings = await request('/api/resources/directories/settings', 'PATCH', { roots: useDefaults ? null : roots });
    $('directory-settings').close();
    view.selected.clear();
    feedback(roots.length ? '扫描范围已保存，正在更新目录列表。' : '已关闭目录自动发现。');
    await poller.refresh(loadWorkspace);
  });

  for (const node of controls) node.addEventListener('click', () => changeScope(node.dataset.resourceScope));
  for (const id of ['filter-resource-kind', 'filter-resource-project', 'filter-resource-state', 'search-resources',
    'filter-directory-category', 'filter-directory-status', 'usage-order']) {
    listen(id, id === 'search-resources' ? 'input' : 'change', () => {
      if (id === 'filter-resource-kind') {
        $('filter-directory-category').value = '';
        $('filter-directory-status').value = '';
      }
      view.page = 0;
      renderResources();
    });
  }
  for (const [id, step] of [['previous-resources', -1], ['next-resources', 1]]) {
    listen(id, 'click', () => {
      view.page = Math.max(0, view.page + step);
      renderResources();
      $('inventory-title').scrollIntoView({ block: 'nearest' });
    });
  }
  for (const node of document.querySelectorAll('[data-close-resource-dialog]')) {
    node.addEventListener('click', () => $(node.dataset.closeResourceDialog).close());
  }
  listen('scan-resources', 'click', async () => {
    const button = $('scan-resources');
    button.disabled = true;
    try {
      await request('/api/resources/scan', 'POST');
      feedback('已请求刷新探测。');
      await poller.refresh(loadWorkspace);
    } catch (error) {
      feedback(error.message, true);
    } finally {
      button.disabled = Boolean(view.scan.scanning);
    }
  });
  listen('add-resource', 'click', () => openEditor());
  listen('add-project', 'click', openProjectEditor);
  listen('add-owner-project', 'click', openProjectEditor);
  listen('resource-kind', 'change', renderEditorKind);
  listen('owner-search', 'input', renderOwners);
  listen('activity-form', 'submit', (event) => {
    event.preventDefault();
    view.history.from = $('activity-from').value;
    view.history.to = $('activity-to').value;
    void loadActivity(false);
  });
  listen('more-activity', 'click', () => void loadActivity(true));
  listen('resource-detail', 'close', () => {
    view.detail = null;
    view.history.requestId += 1;
  });
  listen('edit-resource', 'click', () => openEditor(view.detail));
  listen('archive-resource', 'click', () => {
    $('archive-resource-name').textContent = `${view.detail.name}的历史会保留，归档后停止记录。`;
    setMessage('archive-error');
    $('resource-archive-confirm').showModal();
  });

  submitForm('resource-form', 'save-resource', 'editor-error', async () => {
    const editor = view.editor;
    const payload = resourcePayload({
      name: $('resource-name').value,
      kind: $('resource-kind').value,
      path: $('resource-path').value,
      category: $('resource-category').value,
      linkedVmId: $('resource-vm').value,
      owners: editor.owners,
      existing: editor.existing,
      detected: editor.detected,
    });
    const id = editor.existing?.id;
    await request(id ? `/api/resources/${encodeURIComponent(id)}` : '/api/resources', id ? 'PATCH' : 'POST', payload);
    $('resource-editor').close();
    feedback(id ? '登记已更新。' : '资源已登记。');
    if (!id) changeScope('registered');
    await poller.refresh(loadWorkspace);
    if (id && view.detail?.id === id) void loadActivity(false);
  });

  submitForm('resource-project-form', 'save-resource-project', 'resource-project-error', async () => {
    const name = $('resource-project-name').value.trim();
    const added = await request('/api/resource-projects', 'POST', { name });
    view.projects = [...view.projects.filter((project) => project.id !== added.id), added];
    $('resource-project-editor').close();
    feedback('项目已创建。');
    if ($('resource-editor').open) {
      view.editor.owners.add(added.id);
      $('owner-search').value = '';
      renderOwners();
    }
    await poller.refresh(loadWorkspace);
  });

  submitForm('archive-form', 'confirm-archive', 'archive-error', async () => {
    await request(`/api/resources/${encodeURIComponent(view.detail.id)}`, 'DELETE');
    $('resource-archive-confirm').close();
    $('resource-detail').close();
    feedback('资源已归档。');
    changeScope('archived');
  });

  window.addEventListener('pagehide', () => poller.stop());
  window.addEventListener('pageshow', (event) => {
    if (event.persisted) void poller.start();
  });
  void poller.start();
}

if (typeof document !== 'undefined' && document.getElementById('resource-rows')) mountWorkspace(document);

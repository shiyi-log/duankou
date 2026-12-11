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
const COMMON_STATES = { active: '活跃', inactive: '未活跃', unknown: '待确认' };
const PAGE_SIZE = 40;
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

export function filterResources(items, { scope, kind, project, state, search }, projectNames = new Map()) {
  const query = search?.trim().toLowerCase();
  return items.filter((item) => {
    if (scope === 'archived' ? !item.archived : item.archived) return false;
    if ((scope === 'registered' && !item.id) || (scope === 'discovered' && item.id)) return false;
    if ((kind && item.kind !== kind) || (state && (item.state || 'unknown') !== state)) return false;
    const owners = item.project_ids || [];
    if (project === '__unassigned__' ? owners.length : project && !owners.includes(project)) return false;
    const subject = [item.name, displayPath(item), item.provider, ...owners.map((id) => projectNames.get(id))];
    return !query || subject.some((value) => value && String(value).toLowerCase().includes(query));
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

export function resourcePayload({ name, kind, path, linkedVmId, owners, existing, detected }) {
  const changes = { name: name.trim(), project_ids: [...owners] };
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

  function renderResourceRow(item) {
    const row = el('tr');
    const identity = append(append(row, 'td'), 'div', null, 'resource-identity');
    append(identity, 'strong', item.name);
    const source = PROVIDERS[item.provider] || item.provider;
    const type = KINDS[item.kind] || item.kind;
    append(identity, 'small', source ? `${type} · ${source}` : type);
    if (displayPath(item)) append(identity, 'small', displayPath(item), 'resource-path');
    const ownerCell = append(row, 'td');
    ownerCell.dataset.label = '项目归属';
    const owners = append(ownerCell, 'div', null, 'project-tags');
    for (const name of ownersText(item.project_ids)) append(owners, 'span', name, 'project-tag');
    if (!owners.hasChildNodes()) append(owners, 'span', '未分配', 'resource-observation');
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

  function renderResources() {
    const active = document.activeElement?.dataset.resourceKey;
    $('registered-count').textContent = view.loaded ? String(view.resources.filter((item) => item.id).length) : '';
    $('discovered-count').textContent = view.loaded ? String(view.resources.filter((item) => !item.id).length) : '';
    const chosen = view.scope === 'archived' ? view.archived : view.resources;
    const names = new Map(view.projects.map((item) => [item.id, item.name]));
    const matches = filterResources(chosen, {
      scope: view.scope,
      kind: $('filter-resource-kind').value,
      project: $('filter-resource-project').value,
      state: $('filter-resource-state').value,
      search: $('search-resources').value,
    }, names);
    const totalPages = Math.max(1, Math.ceil(matches.length / PAGE_SIZE));
    view.page = Math.min(view.page, totalPages - 1);
    const start = view.page * PAGE_SIZE;
    const end = Math.min(start + PAGE_SIZE, matches.length);
    const rows = $('resource-rows');
    rows.replaceChildren(...matches.slice(start, end).map(renderResourceRow));
    if (active) [...rows.querySelectorAll('button')].find((node) => node.dataset.resourceKey === active)?.focus({ preventScroll: true });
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
    ];
    if (readArchive) requests.push(request('/api/resources?scope=archived'));
    const [resources, projects, archived] = await Promise.allSettled(requests);
    if (resources.status === 'fulfilled') {
      view.resources = resources.value.items || [];
      view.loaded = true;
      view.listError = '';
      renderScan(resources.value);
    } else {
      view.listError = resources.reason.message;
      $('scan-summary').textContent = '无法连接资源接口，正在重试';
    }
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
      && (!search || item.name.toLowerCase().includes(search)));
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
      return row;
    });
    $('owner-options').replaceChildren(...(rows.length ? rows
      : [el('p', view.projectError ? '无法读取项目列表' : search ? '没有匹配的项目' : '暂无可关联的项目', 'resource-owner-option')]));
    renderOwnerCount();
  }

  function openEditor(existing = null, detected = null) {
    const item = existing || detected || {};
    view.editor = {
      existing, detected, owners: new Set(item.project_ids || []),
      locked: new Set(item.port_project_ids || []),
    };
    $('editor-title').textContent = existing ? '修改登记' : '登记资源';
    $('resource-kind').value = item.kind || $('filter-resource-kind').value || 'vm';
    $('resource-kind').disabled = Boolean(existing || detected);
    $('resource-name').value = item.name || '';
    $('resource-path').value = displayPath(item);
    $('resource-path').readOnly = Boolean(existing || detected);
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
    $('resource-detail-meta').replaceChildren(...fields.map(([label, value]) => {
      const field = el('div', null, label === '本机路径' ? 'meta-path' : null);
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

  const poller = createSnapshotPoller(loadWorkspace, { intervalMs: 5000 });
  for (const node of controls) node.addEventListener('click', () => changeScope(node.dataset.resourceScope));
  for (const id of ['filter-resource-kind', 'filter-resource-project', 'filter-resource-state', 'search-resources']) {
    listen(id, id === 'search-resources' ? 'input' : 'change', () => {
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

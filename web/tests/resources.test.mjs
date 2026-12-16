import test from 'node:test';
import assert from 'node:assert/strict';
import {
  activityQuery, directoryBatchPayload, durationText, filterResources, parseDirectoryRoots, resourcePayload,
  sortDirectories, usageBytes, usageChange, usageDays,
} from '../resources.js';

test('占用趋势跨年按自然日排列，保留空缺和零值，每天取最后一条有效样本', () => {
  const today = new Date(2026, 0, 2, 8);
  const point = (day, bytes, hour = 12) => ({ at: new Date(2026, 0, day, hour).getTime() / 1000, bytes });
  const days = usageDays([point(-30, 400), point(0, 220), point(0, 120, 8),
    point(1, -1), point(2, 0, 6), point(2, null, 7), point(3, 150)], today);
  assert.equal(days.length, 30);
  assert.equal(days[0].label, '12/4');
  assert.equal(days[27].label, '12/31');
  assert.equal(days[28].label, '1/1');
  assert.equal(days[28].sample, undefined);
  assert.equal(days[29].label, '1/2');
  assert.deepEqual(days.filter((day) => day.sample).map((day) => day.sample.bytes), [220, 0]);
  assert.equal(today.getHours(), 8);
});

test('资源筛选组合区分发现、登记和归档，支持共享目录按多个项目查找', () => {
  const directory = { id: 'd', kind: 'directory', name: '编译目录', path: '/work/shared', project_ids: ['a', 'b'], state: 'active' };
  const discovered = { kind: 'vm', name: '虚拟机', project_ids: [], state: 'unknown' };
  const archived = { id: 'old', kind: 'vm', archived: true, name: '旧机器', project_ids: ['b'] };
  const resources = [directory, discovered, archived];
  const projects = new Map([['a', '订单'], ['b', '消息']]);

  assert.deepEqual(filterResources(resources, { scope: 'registered', project: 'a', state: 'active', search: 'shared' }, projects), [directory]);
  assert.deepEqual(filterResources(resources, { scope: 'all', kind: 'directory', project: 'b', search: '消息' }, projects), [directory]);
  assert.deepEqual(filterResources(resources, { scope: 'discovered', project: '__unassigned__', state: 'unknown' }), [discovered]);
  assert.deepEqual(filterResources(resources, { scope: 'archived' }), [archived]);
  assert.deepEqual(filterResources(resources, { scope: 'all' }), [directory, discovered]);
});

test('时间筛选覆盖结束日的完整本地日历日并保持分页游标', () => {
  const query = new URLSearchParams(activityQuery('2026-03-08', '2026-03-08', 'old+=/%'));
  assert.equal(Number(query.get('from')), new Date(2026, 2, 8).getTime() / 1000);
  assert.equal(Number(query.get('to')), new Date(2026, 2, 9).getTime() / 1000);
  assert.equal(query.get('cursor'), 'old+=/%');
  assert.throws(() => activityQuery('2026-03-09', '2026-03-08'), /起始日/);
});

test('区分探测登记、目录登记、无探测资源登记和虚拟盘改绑', () => {
  const owners = new Set(['a', 'b']);
  const common = { name: '测试资源 ', path: ' /work/shared ', owners };
  assert.deepEqual(resourcePayload({ ...common, kind: 'directory' }), {
    name: '测试资源', kind: 'directory', provider: 'filesystem', path: '/work/shared', project_ids: ['a', 'b'],
  });
  assert.deepEqual(resourcePayload({ ...common, kind: 'vm' }), {
    name: '测试资源', kind: 'vm', provider: 'manual', project_ids: ['a', 'b'],
  });
  assert.deepEqual(resourcePayload({ ...common, kind: 'disk', linkedVmId: 'vm1', detected: { provider: 'lima', native_key: 'disk1' } }), {
    name: '测试资源', kind: 'disk', provider: 'lima', native_key: 'disk1', project_ids: ['a', 'b'], linked_vm_id: 'vm1',
  });
  const existing = { id: 'disk1', linked_vm_id: 'archived-vm' };
  assert.deepEqual(resourcePayload({ ...common, kind: 'disk', linkedVmId: 'archived-vm', existing }), {
    name: '测试资源', project_ids: ['a', 'b'],
  });
  assert.deepEqual(resourcePayload({ ...common, kind: 'disk', linkedVmId: '', existing }), {
    name: '测试资源', project_ids: ['a', 'b'], linked_vm_id: null,
  });
  assert.deepEqual(resourcePayload({ ...common, kind: 'disk', linkedVmId: 'new-vm', existing }), {
    name: '测试资源', project_ids: ['a', 'b'], linked_vm_id: 'new-vm',
  });
});

test('活跃时长区分未知和零秒，支持超过一天的累计时长', () => {
  assert.equal(durationText(null), '—');
  assert.equal(durationText(0), '0 秒');
  assert.equal(durationText(60), '1 分钟');
  assert.equal(durationText(90060), '25 小时 1 分钟');
});

test('目录分类与路径状态可以组合筛选，路径异常不含状态未知或非目录资源', () => {
  const issues = ['missing', 'moved', 'replaced', 'inaccessible', 'unmounted'].map((status) => ({
    id: status, kind: 'directory', category: 'test', directory_status: status,
  }));
  const unknown = { id: 'old', kind: 'directory', category: null, directory_status: 'unknown' };
  const healthy = { id: 'root', kind: 'directory', category: 'main', directory_status: 'ok' };
  const items = [...issues, unknown, healthy, { id: 'volume', kind: 'volume', directory_status: 'missing' }];
  const filter = (criteria) => filterResources(items, { scope: 'registered', ...criteria });
  assert.deepEqual(filter({ directoryStatus: 'issues' }), issues);
  for (const item of [...issues, unknown, healthy]) {
    assert.deepEqual(filter({ directoryStatus: item.directory_status }), [item]);
  }
  assert.deepEqual(filter({ category: 'other' }), [unknown]);
  assert.deepEqual(filter({ category: 'main', directoryStatus: 'issues' }), []);
  assert.deepEqual(filter({ category: 'test', directoryStatus: 'moved' }), [issues[1]]);
});

test('可搜索主仓库、移动目标、识别依据和建议项目，建议归属不会替代实际归属', () => {
  const item = {
    kind: 'directory', name: '演示', path: '/work/demo', main_path: '/repos/shop',
    moved_to: '/archive/demo', markers: ['Git 工作树'], project_ids: [], suggested_project_ids: ['p'],
  };
  const projects = new Map([['p', '商城']]);
  const filter = (criteria) => filterResources([item], { scope: 'discovered', ...criteria }, projects);
  for (const search of ['SHOP', '/archive', '工作树', '商城']) {
    assert.deepEqual(filter({ search }), [item]);
  }
  assert.deepEqual(filter({ project: 'p' }), []);
  assert.deepEqual(filter({ project: '__unassigned__', search: '商城' }), [item]);
});

test('目录登记提交已选分类和归属，探测候选只提交标识，其他类型不携带分类', () => {
  const common = { kind: 'directory', name: '演示', owners: new Set(['a']), path: '/work/demo', category: 'worktree' };
  const detected = { provider: 'filesystem', native_key: 'candidate1', suggested_project_ids: ['b'] };
  const changes = { name: '演示', project_ids: ['a'], category: 'worktree' };
  assert.deepEqual(resourcePayload({ ...common, detected }), {
    ...changes, kind: 'directory', provider: 'filesystem', native_key: 'candidate1',
  });
  assert.deepEqual(resourcePayload(common), {
    ...changes, kind: 'directory', provider: 'filesystem', path: '/work/demo',
  });
  assert.deepEqual(resourcePayload({ ...common, existing: { id: 'd' } }), changes);
  assert.ok(!('category' in resourcePayload({ ...common, category: '' })));
  assert.ok(!('category' in resourcePayload({ ...common, kind: 'vm' })));
});

test('批量登记逐项采用建议归属和分类，忽略与恢复只提交各自所需标识', () => {
  const candidates = [
    { native_key: 'one', category: 'worktree', suggested_project_ids: ['a', 'b'], path: '/work/one' },
    { native_key: 'two', path: '/work/two' },
  ];
  assert.deepEqual(directoryBatchPayload('register', candidates), {
    action: 'register',
    items: [
      { native_key: 'one', category: 'worktree', project_ids: ['a', 'b'] },
      { native_key: 'two', category: 'other', project_ids: [] },
    ],
  });
  assert.deepEqual(directoryBatchPayload('ignore', candidates), {
    action: 'ignore', items: [{ native_key: 'one' }, { native_key: 'two' }],
  });
  assert.deepEqual(directoryBatchPayload('unignore', ['/work/one']), {
    action: 'unignore', items: [{ path: '/work/one' }],
  });
});

test('批量操作校验动作及每批 1 至 100 项的限制', () => {
  const candidates = Array.from({ length: 100 }, (_, index) => ({ native_key: String(index) }));
  assert.equal(directoryBatchPayload('ignore', candidates).items.length, 100);
  assert.throws(() => directoryBatchPayload('ignore', []));
  assert.throws(() => directoryBatchPayload('register', [...candidates, { native_key: 'extra' }]));
  assert.throws(() => directoryBatchPayload('delete', candidates));
});

test('扫描范围按行解析绝对路径并去重，空列表关闭扫描，最多 32 个根目录', () => {
  assert.deepEqual(parseDirectoryRoots('  /work/a b  \r\n\n/work/项目\n/work/a b'), ['/work/a b', '/work/项目']);
  assert.deepEqual(parseDirectoryRoots(' \n '), []);
  assert.throws(() => parseDirectoryRoots('/valid\nrelative/path'));
  const roots = Array.from({ length: 32 }, (_, index) => '/root/' + index);
  assert.deepEqual(parseDirectoryRoots([...roots, roots[0]].join('\n')), roots);
  assert.throws(() => parseDirectoryRoots([...roots, '/extra'].join('\n')));
});

test('目录占用按二进制单位展示，保留零值、单位边界和两位小数以内的精度', () => {
  assert.equal(usageBytes(0), '0 B');
  assert.equal(usageBytes(1023), '1023 B');
  assert.equal(usageBytes(1024), '1 KiB');
  assert.equal(usageBytes(1536), '1.5 KiB');
  assert.equal(usageBytes(1777), '1.74 KiB');
  assert.equal(usageBytes(1024 ** 2), '1 MiB');
  assert.equal(usageBytes(1024 ** 3), '1 GiB');
  assert.equal(usageBytes(1024 ** 4), '1 TiB');
  assert.equal(usageBytes(1024 ** 5), '1 PiB');
  assert.equal(usageBytes(-1), '—');
});

test('近七天占用变化保留增减方向，缺少基准或无效数字显示未知', () => {
  assert.equal(usageChange(0), '0 B');
  assert.equal(usageChange(256), '+256 B');
  assert.equal(usageChange(-1536), '−1.5 KiB');
  assert.equal(usageChange(2 * 1024 ** 3), '+2 GiB');
  for (const value of [null, undefined, '0', false, NaN, Infinity, -Infinity]) {
    assert.equal(usageBytes(value), '—');
    assert.equal(usageChange(value), '—');
  }
});

test('目录占用和增量各自排序，零值参与、缺失值始终靠后，同值保持原顺序', () => {
  const items = Object.freeze(['new', 'empty', 'down', 'up', 'same'].map((id) => ({ id, kind: 'directory' })));
  const usage = {
    new: { status: 'ok', bytes: 200, change_7d: null },
    empty: { status: 'ok', bytes: 0, change_7d: 0 },
    down: { status: 'ok', bytes: 100, change_7d: -50 },
    up: { status: 'ok', bytes: 100, change_7d: 50 },
    same: { status: 'ok', bytes: 50, change_7d: 0 },
  };
  const ordered = (order) => sortDirectories(items, usage, order).map((item) => item.id);
  assert.deepEqual(ordered('size-desc'), ['new', 'down', 'up', 'same', 'empty']);
  assert.deepEqual(ordered('size-asc'), ['empty', 'same', 'down', 'up', 'new']);
  assert.deepEqual(ordered('change-desc'), ['up', 'empty', 'same', 'down', 'new']);
  assert.deepEqual(ordered('change-asc'), ['down', 'empty', 'same', 'up', 'new']);
  assert.deepEqual(ordered(''), ['new', 'empty', 'down', 'up', 'same']);
});

test('混合资源排序只采纳已登记且完整的目录样本，其他项原序后置', () => {
  const valid = { id: 'valid', kind: 'directory' };
  const missing = [
    { id: 'vm', kind: 'vm' },
    { id: 'archived', kind: 'directory', archived: true },
    { id: null, kind: 'directory' },
    { id: 'partial', kind: 'directory' },
    { id: 'unavailable', kind: 'directory' },
    { id: 'pending', kind: 'directory' },
  ];
  const sample = { status: 'ok', bytes: 100, change_7d: -10 };
  const usage = {
    valid: { status: 'ok', bytes: 1, change_7d: 1 }, vm: sample, archived: sample, null: sample,
    partial: { ...sample, status: 'partial' }, unavailable: { ...sample, status: 'unavailable' },
  };
  for (const order of ['size-desc', 'size-asc', 'change-desc', 'change-asc']) {
    assert.deepEqual(sortDirectories([...missing, valid], usage, order), [valid, ...missing]);
  }
});

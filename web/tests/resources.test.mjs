import test from 'node:test';
import assert from 'node:assert/strict';
import {
  activityQuery, directoryBatchPayload, durationText, filterResources, parseDirectoryRoots, resourcePayload,
} from '../resources.js';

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

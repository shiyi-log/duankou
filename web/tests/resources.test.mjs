import test from 'node:test';
import assert from 'node:assert/strict';
import { activityQuery, durationText, filterResources, resourcePayload } from '../resources.js';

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

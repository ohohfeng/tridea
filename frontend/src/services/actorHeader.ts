/**
 * 项目端点的 **`X-Actor` 头取值**（纯函数，卡 f7fd8008 复核回归修复）。
 *
 * ── 为什么需要它 ──────────────────────────────────────────────────────────────
 * 任务端点的身份通道是 body 里的 `by`；**项目端点走 `X-Actor` 头**
 * （`ProjectCreate` / `ProjectUpdate` 都是 `extra="forbid"` ⇒ 往 body 塞 `by` 直接 422）。
 * 修前前端**从不发这个头**，而 D 的缺身份口径改成 `unattributed` 之后，
 * **UI 上真人的项目编辑/归档被系统性记成 unattributed**（修前是 `human`）——
 * 等于把真人降级，违反"别把真人降级"这条原则。
 *
 * ── 取值口径（与服务端 `app/schemas/insight.py::actor_name_error` 对齐）─────────────
 * 后端只认两种形态：`human` 与 `agent:<name>`。而设置页允许填"某人名字"（裸名）——
 * 那种情况按**真人**记 `human`：
 *   · 不是降级（`human` 正是"真人"的准确值，`unattributed` 才是降级）；
 *   · 也不因为一个服务端本来就不认的裸名把写操作打成 **422**（那是把"记谁"变成"能不能写"）。
 */

/** 后端 `X-Actor` 认的形态：`human` | `agent:<name>`（字符集判据在服务端）。 */
export const ACTOR_HUMAN = 'human'

/** 把本机保存的 operator 映射成 `X-Actor` 的值（空 ⇒ 调用方不应发这个头）。 */
export function actorHeaderValue(operator: string | null | undefined): string {
  const v = (operator ?? '').trim()
  if (!v) return ''
  if (v === ACTOR_HUMAN) return ACTOR_HUMAN
  if (v.startsWith('agent:')) return v
  // 裸名（人写的名字）⇒ 按真人记 human（见文件头注释的两条理由）
  return ACTOR_HUMAN
}

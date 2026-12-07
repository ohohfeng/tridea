import { V4Shell } from '../components/V4Shell'

/**
 * 端到端流程 —— 对照 docs/prototype/v4-ui-preview.html VIEWS.flow（742-768 行）。
 * 7 个垂直流程节点，节点间用竖线 + CSS 三角箭头相连；第 5 节点后有一行缩进分支说明。
 */

type NodeKind = 'keep' | 'new' | 'ext'
type BadgeKind = 'keep' | 'new' | 'ext'

const NODES: {
  i: number
  kind: NodeKind
  t: string
  d: string
  badge: BadgeKind
  bl: string
}[] = [
  { i: 1, kind: 'keep', t: '捕获 · 漂流瓶 Inbox', d: '写纸条 → embedding 入向量库，随手记下不确定的想法', badge: 'keep', bl: '原有' },
  { i: 2, kind: 'new', t: '提升为任务 / 直接建卡', d: '一键 promote 或 Ctrl+K 快速捕获，落板即带时间戳', badge: 'new', bl: '新增' },
  { i: 3, kind: 'new', t: '归属到项目（项目注册表）', d: '每个任务挂到一个已有项目，项目档案含方向/技术栈/痛点/完成度', badge: 'new', bl: '新增' },
  { i: 4, kind: 'new', t: '任务板：整理 · 排序 · 排期', d: '按优先级 + 依赖拓扑 + 估时排出建议顺序，可拖拽改归属，随时调整', badge: 'new', bl: '新增' },
  { i: 5, kind: 'new', t: '自优化：建议卡', d: '重叠 / 改向 / 风险 / 优化四类建议，每条带依据引用与风险，采纳即转任务', badge: 'new', bl: '新增' },
  { i: 6, kind: 'new', t: '融合升级：Combo + 项目档案 → 改进 Spec', d: '原有 Combo/Spec 链路不变，新增把目标项目档案注入上下文，产出针对已有项目的方案', badge: 'ext', bl: '扩展' },
  { i: 7, kind: 'new', t: 'CLI / Agent 执行与回写', d: 'agent 通过 tridea 命令读任务、标记完成、填写备注，UI 实时反映并留来源徽章', badge: 'new', bl: '新增' },
]

export function FlowPage() {
  return (
    <V4Shell>
      <style>{`
        .flow{display:flex;flex-direction:column;align-items:center;gap:0;margin-top:18px}
        .fnode{width:min(560px,100%);background:var(--surface);border:1px solid var(--border);border-radius:var(--radius);
          padding:13px 16px;box-shadow:var(--shadow);display:flex;gap:12px;align-items:flex-start;transition:all .18s}
        .fnode:hover{transform:translateX(3px);box-shadow:var(--shadow-lg)}
        .fnode .idx{width:24px;height:24px;border-radius:8px;display:grid;place-items:center;font-size:11.5px;font-weight:750;
          flex-shrink:0;color:#fff;background:var(--sky)}
        .fnode.new .idx{background:var(--action-bg);color:var(--action-text)}
        .fnode.keep .idx{background:var(--muted);color:var(--bg2)}
        .fnode .ft{font-weight:660;font-size:13.5px}
        .fnode .fd{font-size:11.8px;color:var(--muted);margin-top:3px;line-height:1.55}
        .fnode .fb{margin-left:auto;flex-shrink:0;font-size:10.5px;padding:2px 8px;border-radius:20px;font-weight:650}
        .fb.new{background:var(--accent-soft);color:var(--accent-ink)}
        .fb.keep{background:var(--surface2);color:var(--text);border:1px solid var(--border)}
        .fb.ext{background:var(--lemon);color:#5C480B}
        .farrow{width:2px;height:22px;background:var(--border2);position:relative}
        .farrow::after{content:'';position:absolute;bottom:-1px;left:-4px;border:5px solid transparent;border-top-color:var(--border2)}
        .fbranch{display:flex;gap:12px;align-items:center;font-size:11.5px;color:var(--muted);margin:4px 0}
        .fside{width:min(560px,100%);display:flex;justify-content:flex-end}
        .fside .fnode{width:76%;opacity:.92}
      `}</style>

      <div className="flow">
        {NODES.map((n, idx) => (
          <div key={n.i} style={{ display: 'contents' }}>
            {idx === 5 && (
              <div className="fbranch">
                <span className="fside">
                  <span style={{ fontSize: '11px' }}>↺ 采纳后回到任务板</span>
                </span>
              </div>
            )}
            <div className={`fnode ${n.kind}`}>
              <span className="idx">{n.i}</span>
              <div style={{ minWidth: 0 }}>
                <div className="ft">{n.t}</div>
                <div className="fd">{n.d}</div>
              </div>
              <span className={`fb ${n.badge}`}>{n.bl}</span>
            </div>
            {idx < NODES.length - 1 && <div className="farrow" />}
          </div>
        ))}
      </div>

      <div className="note-tip">
        <b>闭环要点：</b>第 5 步的建议<b>永不自动执行</b>，必须人工确认后转任务；第 7 步 agent 的每次写入都进 activity_log，可追溯、可回滚。
        原有漂流瓶 → Combo → Spec 链路（灰色节点 1）保持可独立使用，不与新流程强绑定。
      </div>
    </V4Shell>
  )
}

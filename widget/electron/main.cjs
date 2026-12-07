/**
 * T-50 W1：Electron 主进程。
 *
 * 窗口形态对齐原型（docs/prototype/v4-widget-preview.html）：
 *   面板 380px 宽、圆角 + 投影浮动 → 无边框 + 透明背景窗口，圆角由 .w-body 的 CSS 负责。
 *   顶栏「置顶」= alwaysOnTop；「收成小条」= 塌缩成 380×44 条；「关闭」= **最小化到后台**（常驻系统托盘）。
 *
 * 关闭语义（老板 2026-09-19 反馈「关掉之后后台也退出了」）：
 *   任何关闭路径（✕ 按钮 / Alt+F4 / 任务栏关闭）都只**隐藏窗口**，进程继续在托盘常驻；
 *   真正的退出只有托盘右键菜单的「退出」。为此还补了单实例锁：再次启动 = 唤回已有窗口
 *   （否则「后台常驻」没有找回入口，等于把窗口丢进黑洞 —— 修前就完全没有托盘）。
 *
 * 主界面地址可配：env TRIDEA_UI_URL（默认容器版 http://127.0.0.1:8010，dev 可指 3001）。
 */
const { app, BrowserWindow, ipcMain, shell, Tray, Menu, nativeImage, screen } = require('electron')
const path = require('node:path')
const fs = require('node:fs')

const DEV_URL = process.env.VITE_DEV_SERVER_URL || ''
const UI_URL = process.env.TRIDEA_UI_URL || 'http://127.0.0.1:8010'

// 验收用：设 WIDGET_DEBUG_PORT=9222 时可被 Playwright connectOverCDP 直驱真实窗口截图
// （对应 desktop-ui-visual-verification skill 的 CDP 直驱路线；不设则完全无副作用）
if (process.env.WIDGET_DEBUG_PORT) {
  app.commandLine.appendSwitch('remote-debugging-port', process.env.WIDGET_DEBUG_PORT)
}

// 面板 380px 宽 + 四周 PAD 透明边。PAD 必须 ≥ 投影最大外扩（offsetY + blur）= 6+16=22，否则阴影被窗口边缘硬切
// —— 老板 2026-09-19 反馈「阴影边缘过渡不自然」的根因就是原来 12px 装不下 blur 24px 的投影。
const PAD = 24
const PANEL_W = 380
const MAX_PANEL_H = 536
const EXPANDED = { width: PANEL_W + PAD * 2, height: MAX_PANEL_H + PAD * 2 }
const COLLAPSED = { width: PANEL_W + PAD * 2, height: 44 + PAD * 2 }
const MIN_PANEL_H = 132
/* 贴边（老板 2026-09-30 二次纠正：**只做顶部**）：
   原设计上下都吸附，但实测「贴底」会把面板摆在任务栏上沿（workArea 底 == 任务栏顶），
   且手动继续下拖时窗口会进到任务栏底下被盖住（任务栏在 topmost 层优先级更高）⇒ 下边不做了。
   SNAP_IN = 吸附判定的阈值（窗口顶边距屏幕顶）；SNAP_GAP = 脱离落点的带外余量；
   BAR_H   = 吸附收缩后的窄条高度（只留标题栏 —— 复用现有 collapsed 形态）。 */
/* 贴边吸附：**单一阈值 + 退出落点在带外**（老板 2026-09-30 五次反馈后定稿）。
 *
 * 演进过程（每步都是实测踩出来的，别再改回去）：
 *   · 阈值 40（按「窗口 y 距 workArea.y」）⇒ 贴边态 y=−PAD(−24)，要往下拖 40+24=**64px**
 *     才脱离 ⇒ 老板报「不跟手 / 闪回」。
 *   · 改成按「**面板顶边**（y+PAD）≤ 20」⇒ 要求用户把窗口拖到 y ≤ −4 才吸上，
 *     而**手动拖动到不了那里**（老板状态文件实测 `y=0`）⇒ 报「贴不回去 / 没有贴边效果」。
 *   · 试过磁滞（进入 20 / 退出 −8）⇒ **自相矛盾**：退出后落点 y=0 仍在进入带（≤20）内，
 *     状态却是 `edge=null`（验收 T3 抓到）。
 *
 * 定稿：参照系 = **窗口顶边**（`b.y − wa.y`，用户拖动时真正跟随光标、也直观能到达的量）；
 * 判据 = 单一阈值 `SNAP_IN`；**脱离时把窗口推到带外**（见 layoutEdge 的 `!edge` 分支）
 * ⇒ 位置与状态始终自洽，不需要磁滞。
 *
 * | 场景 | 判据/落点 | 值 |
 * |---|---|---|
 * | 未吸附 → 吸附 | `topY <= SNAP_IN` | 8  |
 * | 已吸附 → 脱离 | 判 `topY >= SNAP_IN` 后，落点 `wa.y + SNAP_IN + 2` | 10 |
 *
 * 为什么 8 而不是 20：用户拖到屏幕顶时窗口 y 最小就是 **0**，`0 ≤ 8` 即命中（够好吸）；
 * 而 8px 的带让「往下拖 32px」就能脱离（够跟手）。20 的带会让脱离需要拖 44px，手感偏差。 */
const SNAP_IN = 8
/* 脱离后的落点：workArea 顶 + SNAP_IN + 这个余量 ⇒ 保证落在吸附带**之外**，
   否则会被立刻重新吸回（磁滞方案就是这么自相矛盾的）。 */
const SNAP_GAP = 2
const BAR_H = 44
/* 贴边收成条时，**屏幕上只露出面板的**这么多像素（老板 2026-09-30：「多隐藏一点吧？
   只保留一点像素的贴边效果……现在是整个标题栏都显示的，会遮挡屏幕内容。」）。
 *
 * ⚠️ 必须按**面板底边**定位，不能按窗口上移 —— 面板在窗口内还有 PAD(24) 的透明偏移，
 * 只上移窗口会露多（实测：PEEK_H=6 只上移窗口 ⇒ 屏幕内可见 43px，不是 6px）。
 * 正解：窗口 y = wa.y − (PAD + 面板高) + PEEK_H ⇒ **面板底边**落在屏幕顶下 PEEK_H 处。
 * 面板高 = 窗口高 − 2*PAD（收条时窗口高 = BAR_H + 2*PAD）⇒ 面板高 = BAR_H。
 * ⇒ 窗口 y = wa.y − PAD − BAR_H + PEEK_H（PEEK_H=6、BAR_H=44 ⇒ y = −62）。
 *
 * 效果：屏幕内只露 6px 面板（浅色 + 边框 ⇒ 有视觉提示），其余在屏幕外；
 * 面板下方到窗口底是透明 padding ⇒ 穿透，不挡点击；悬停区 y ∈ [0, 6] 仍能命中（光标一到顶部就展开）。
 * 调这个值即可控制"隐蔽程度"：小 = 更隐蔽，大 = 更醒目。 */
const PEEK_H = 6
/* 悬停命中区**向下**额外扩展的像素：收条时屏幕上只露 PEEK_H(6) 像素，
   光标要精确停在 6px 内才好命中太苛刻 ⇒ 向下扩到面板下方的透明区。
   那里是**穿透**的（不影响点击别的程序），且悬停由主进程轮询光标判定（不依赖鼠标事件）
   ⇒ 扩它零风险、命中体验明显变好。 */
const HOVER_EXTEND = 12
const HIT_POLL_MS = 80
/* 面板边界容差（像素）：边界像素算「面板内」，避免光标停在边上时反复翻转 */
const HIT_HYST_PX = 3
/** 生产模式加载的 dist 目录（用于判定「这个 file:// 导航是不是我们自己的页面」） */
const DIST_DIR = path.join(__dirname, '..', 'dist').replace(/\\/g, '/')

/**
 * 导航白名单（安全护栏）：窗口只准待在自己的页面上。
 *
 * 为什么需要（实测事故 2026-09-19）：验收时开着 WIDGET_DEBUG_PORT=9333，挂件窗口的页面被**外部客户端
 * 导航走了**（变成 file:///X:/Workspace/.../pelican-bicycle.html?still=1），老板看到的正是「小挂件显示不属于它的内容」。
 * 根因不是挂件去读了别人，而是**它自己没有任何导航拦截**：任何能连上调试端口的客户端（或往窗口里拖一个文件）
 * 都能把它导航到任意页面。调试端口是排查/验收的必要手段，所以护栏要加在窗口这一层。
 */
function isAllowedNav(rawUrl) {
  try {
    const u = new URL(rawUrl)
    if (DEV_URL) return u.origin === new URL(DEV_URL).origin // dev：只认自己的 vite origin
    if (u.protocol !== 'file:') return false // 生产：只认本地文件
    const p = decodeURIComponent(u.pathname).replace(/^\//, '')
    return p.startsWith(DIST_DIR) // 且必须在自己的 dist 目录下
  } catch {
    return false
  }
}

/** 窗口该待的页面（看门狗用它回退） */
const HOME_URL = DEV_URL || 'file:///' + path.join(__dirname, '..', 'dist', 'index.html').replace(/\\/g, '/')

function guardNavigation(contents) {
  contents.on('will-navigate', (e, url) => {
    if (isAllowedNav(url)) return
    e.preventDefault()
    console.warn('[nav] 已拦截外部导航（挂件只准待在自己的页面）:', url)
    if (/^https?:/i.test(url)) shell.openExternal(url) // http(s) 交给系统浏览器，别闷掉
  })
  contents.on('will-redirect', (e, url) => {
    if (!isAllowedNav(url)) {
      e.preventDefault()
      console.warn('[nav] 已拦截外部重定向:', url)
    }
  })
  /* 窗口内不许开新窗口（webview <a target=_blank> 之类）；http(s) 转系统浏览器 */
  contents.setWindowOpenHandler(({ url }) => {
    if (/^https?:/i.test(url)) shell.openExternal(url)
    return { action: 'deny' }
  })

  /* 兜底看门狗（**必须有**）：will-navigate 只对「用户/页面发起」的导航触发，**程序化导航不触发** ——
     实测：CDP 的 Page.navigate 能绕过 will-navigate 把窗口导航走（正是 2026-09-19 那次事故的路径）。
     所以这里在导航真正开始时再核一次：非法目标 → 停掉它 + 拉回自己的页面。

     ⚠️ 两个必须遵守的实现约束（都踩过）：
       1) **不能在 did-start-navigation 回调里同步 loadURL** —— 与进行中的导航重入会让渲染进程崩溃
          （实测：同步调用后进程直接退出，日志只留 crashpad not connected）；
          改 setImmediate 推迟到当前事件循环之后，并用 recovering 防重入。
       2) 拉回失败不能把窗口丢在空白页 —— 失败时退回 reload 自己的页面。 */
  let recovering = false
  contents.on('did-start-navigation', (_e, url, isInPlace, isMainFrame) => {
    if (!isMainFrame || isInPlace) return
    if (isAllowedNav(url)) return
    if (recovering) return
    recovering = true
    console.warn('[nav] 看门狗：拦截非法导航 →', url)
    setImmediate(() => {
      try { contents.stop() } catch { /* 已停 */ }
      contents.loadURL(HOME_URL)
        .catch((err) => { console.warn('[nav] 回退失败，改用 reload：', String(err).slice(0, 80)); try { contents.reload() } catch { /* ignore */ } })
        .finally(() => { recovering = false })
    })
  })

  /* 渲染进程崩了就自恢复：这次事故里渲染进程崩溃导致整个挂件像「退出」了一样消失，
     老板看到的就是「关了就没了 / 显示别的画面」。崩溃后自动重载自己的页面，别留着空白壳。 */
  contents.on('render-process-gone', (_e, details) => {
    console.error('[renderer] 进程异常终止:', details && details.reason)
    if (isQuitting) return
    setTimeout(() => { try { contents.loadURL(HOME_URL) } catch { /* ignore */ } }, 500)
  })
  contents.on('unresponsive', () => console.warn('[renderer] 无响应（界面可能卡住）'))
}

/** @type {BrowserWindow | null} */
let win = null
/** @type {Tray | null} */
let tray = null
let collapsed = false
/** 只有托盘菜单「退出」把它置 true；window-all-closed 靠它区分「关窗」与「真退出」 */
let isQuitting = false
/** 首次最小化给一次托盘气泡，避免老板以为程序没了 */
let trayHinted = false
/** 「已在运行」只提示一次（第二次启动被唤回时用） */
let secondHinted = false

const ASSETS = path.join(__dirname, '..', 'assets')
/* 单实例锁（老板 2026-09-30 复核）：**锁本身是生效的** —— 连点两次的竞态也只留一个窗口，
     实测新进程 5s 内退出。但它有个**副作用**：已有实例时再启动，新进程直接退出、由这里
     `second-instance` 把**旧窗口唤回** ⇒ 跑的是**旧代码**。
     ⇒ 「想拿新代码」必须走**重启**（`重启挂件.cmd` / `重启挂件.ps1` 会先精确杀旧实例），
       不是「再启动一次」。所以唤回时要给一句明确提示（见下），否则用户以为「双击没反应」。 */
const ONE_INSTANCE = app.requestSingleInstanceLock()

/* ---------- 窗口位置记忆（老板 2026-09-20）----------
   只存 x/y，不存尺寸：高度是自适应的（widget:fit 按面板内容调），存了反而会在启动瞬间跳一下。
   写点 = 拖拽结束（moved）/ 移动防抖（move）+ 隐藏到托盘 + 退出前，覆盖「拖过但没关」和「关到托盘」两条路径。 */
const STATE_FILE = path.join(app.getPath('userData'), 'window-state.json')
let moveTimer = null /* 'move' 防抖计时器 */
/** 贴边状态：null = 未吸附 ｜ 'top'（**只做顶部**，老板 2026-09-30 二次纠正；持久化到 window-state.json） */
let edge = null
/** 吸附态下鼠标是否悬停（true = 面板展开，false = 收成窄条） */
let edgeHover = false
/** 展开态的面板高度（随 fit 上报更新）—— 贴边展开/取消贴边时**恢复到这个值**。
    修前用「当前高度」夹取 ⇒ 从窄条展开只能到 180px（验收实测），不是完整面板。 */
let expandedH = EXPANDED.height
/** 面板（`.w-body`）相对窗口的**内边距**（渲染层上报；实测恒为 PAD 四周，折叠/换 tab 时可能变）。
 *  ⚠️ 为什么只报内边距、不报屏幕矩形：窗口位置主进程随时知道（`win.getBounds()`），
 *  而渲染层上报的屏幕坐标**会滞后**（ResizeObserver / 定时器最多 500ms）—— 实测踩过：
 *  窗口拖走后 panelRect 仍停在旧位置 ⇒ 光标明明在面板内却算成「面板外」⇒ 开穿透
 *  ⇒ **挂件点不动（空气墙）+ 抓不住（贴不回去）**。现算就没有滞后。 */
let panelInsets = { dx: PAD, dy: PAD, dw: PAD, dh: PAD }
/** 光标判定轮询定时器 */
let hitTimer = null
/** 当前是否处于「穿透」态（只在翻转时调 setIgnoreMouseEvents，避免高频调用） */
let throughNow = false
/** 是否正在被拖动（Windows：`move` 起、`moved` 止）。
 *  拖动期间**必须停掉悬停摆放与吸附判定** —— 否则 `hitTestTick` 每 80ms 把窗口拽回贴边位
 *  ⇒ 拖离边缘时"闪现/闪回"；`moved` 若在拖动中也触发，还会在松手时"弹回贴边的地方"。
 *  （老板 2026-09-30 实测反馈） */
let dragging = false
/** 拖动兜底计时器（异常路径下 `moved` 不来，避免 dragging 永久为 true） */
let dragTimer = null
/** **程序化移动的期望矩形**：我们自己摆窗口（layoutEdge / clampToWorkArea / fit）时记下目标矩形，
 *  `move` 事件里比较**实际矩形**是否与它逐值一致 —— 一致即说明这次移动是我们摆的，不是用户拖的。
 *
 *  ⚠️ 为什么必须区分：`setBounds/setSize` **同样会触发 `move`** ⇒ 若不区分，一次悬停展开
 *  （setEdgeHover → layoutEdge）就会被误标成「正在拖动」；而 `moved` 只在用户松手时来
 *  （程序化移动不触发）⇒ 无人复位、只能等兜底 ⇒ 这段时间里吸附与悬停**全部失灵**
 *  ⇒ 表现为「有时不跟手、有时闪一下」。
 *
 *  用**矩形比较**而不是「置标志 + 下一拍撤销」：后者依赖事件投递时机（时序假设）实测不可靠；
 *  矩形比较是确定性的 —— 只有恰好被用户拖到同一像素才可能误判，后果仅是那一次不判吸附。
 */
let expectedBounds = null
/** 程序化设置窗口矩形（`move` 事件据此识别为「非用户拖动」） */
function setBoundsProgrammatic(b) {
  if (!win || win.isDestroyed()) return
  expectedBounds = { x: b.x, y: b.y, w: b.width, h: b.height }
  win.setBounds(b)
}
/** 程序化设置窗口尺寸（尺寸变化也算程序化） */
function setSizeProgrammatic(w, h) {
  if (!win || win.isDestroyed()) return
  const cur = win.getBounds()
  expectedBounds = { x: cur.x, y: cur.y, w, h }
  win.setSize(w, h)
}
/** 这次 `move` 是否由我们自己的程序化摆放引起 */
function isProgrammaticMove() {
  if (!expectedBounds || !win || win.isDestroyed()) return false
  const b = win.getBounds()
  return b.x === expectedBounds.x && b.y === expectedBounds.y &&
    b.width === expectedBounds.w && b.height === expectedBounds.h
}

function readState() {
  try {
    return JSON.parse(fs.readFileSync(STATE_FILE, 'utf8')) || {}
  } catch {
    return {} /* 首次运行 / 文件损坏：没有记忆，走默认居中 */
  }
}

function savePos() {
  if (!win || win.isDestroyed()) return
  const b = win.getBounds()
  const nx = Math.round(b.x)
  const ny = Math.round(b.y)
  const st = readState()
  if (st.x === nx && st.y === ny) return /* 位置没变就不写盘：开局 Electron 自己摆位也会触发一次 */
  st.x = nx
  st.y = ny
  st.edge = edge
  try {
    fs.writeFileSync(STATE_FILE, JSON.stringify(st))
  } catch (e) {
    console.warn('[state] 位置写入失败（不影响运行）：' + e.message)
  }
}

/** 恢复位置；保存的坐标已不在任何屏幕内（换显示器/改分辨率/拔外接屏）则丢弃，回落默认居中。 */
function restorePos() {
  const st = readState()
  /* 贴边状态恢复：旧版 state 文件没有 edge 字段 ⇒ 视为未吸附（不崩、不改行为）。 */
  /* 历史 state 可能存着 'bottom'（下边贴边已撤）⇒ 一律视为未吸附，避免把窗口摆回任务栏上沿。 */
  edge = st.edge === 'top' ? 'top' : null
  if (!Number.isFinite(st.x) || !Number.isFinite(st.y)) return {}
  /* 贴边态豁免屏幕校验：贴边时窗口大部分在屏幕外（只露 PEEK_H），按"整个窗口是否与屏幕相交"
     判定可能误判为"不在屏幕内"而回落居中 ⇒ 贴边状态丢失。贴边态位置由 layoutEdge 决定，
     这里只需给出 x。 */
  if (edge) return { x: Math.round(st.x), y: Math.round(st.y) }
  const r = { x: st.x, y: st.y, width: EXPANDED.width, height: EXPANDED.height }
  const onScreen = screen.getAllDisplays().some((d) => {
    const b = d.bounds
    return r.x < b.x + b.width && r.x + r.width > b.x && r.y < b.y + b.height && r.y + r.height > b.y
  })
  if (!onScreen) {
    console.warn('[state] 记忆位置不在任何屏幕内 → 忽略，回落居中')
    return {}
  }
  return { x: Math.round(st.x), y: Math.round(st.y) }
}

/** 托盘图标：32px 基准 + 2x 表示。
 *  来源 = 老板 2026-09-20 提供的 icon/*.png（100×100）→ `npx electron scripts/make-icons.cjs` 派生尺寸；
 *  派生件缺失时退回原图（大图会被系统缩放，但好过托盘没图标）。 */
function trayImage() {
  let base = nativeImage.createFromPath(path.join(ASSETS, 'tray.png'))
  const hi = nativeImage.createFromPath(path.join(ASSETS, 'maintainer@example.test'))
  if (base.isEmpty()) base = nativeImage.createFromPath(path.join(ASSETS, 'app-icon.png'))
  if (!base.isEmpty() && !hi.isEmpty()) {
    base.addRepresentation({ scaleFactor: 2, buffer: hi.toPNG() })
  }
  return base
}

function ensureWindow() {
  if (!win || win.isDestroyed()) createWindow()
  return win
}

function showWindow() {
  /* 找回时一律给**完整面板**：折叠标志复位（否则窗口沿用窄条高度、内容已展开 ⇒ 裁剪）。 */
  collapsed = false
  const w = ensureWindow()
  if (!w) return false
  startHitTest() /* 找回时恢复光标判定轮询 */
  if (w.isMinimized()) w.restore()
  w.show()
  /* 无边框 + alwaysOnTop 窗口最小化后恢复时可能丢置顶 ⇒ 恢复路径统一补一次（老板 2026-09-30）。 */
  w.setAlwaysOnTop(true)
  w.focus()
  return true
}

/* ---------- 上下贴边（老板 2026-09-30 拍板：只做上下） ----------

   形态：拖到窗口顶边离屏幕顶 ≤ SNAP_IN 松手 ⇒ 吸附；吸附后**收成窄条**（只留标题栏，
   复用现有 collapsed 形态 —— 这正是老板说「不需要考虑左右怎么收缩」的原因）；
   鼠标移入窄条 ⇒ 展开完整面板（贴顶向下展开、贴底向上展开）；移出 ⇒ 收回。
   窄条常驻置顶（老板拍板：否则鼠标划不到）。

   为什么不用「独立的小条窗口」：现有 collapsed 已经把「只留标题栏」做好了（CSS 层
   `html.collapsed .tab-float/.w-foot{display:none}`），复用它 = 零重复实现、零视觉分叉。 */

/** 当前窗口所在显示器的 workArea（排除任务栏区域，避免吸附到任务栏底下） */
function currentWorkArea() {
  if (!win || win.isDestroyed()) return null
  const b = win.getBounds()
  return screen.getDisplayNearestPoint({ x: Math.round(b.x + b.width / 2), y: Math.round(b.y + b.height / 2) }).workArea
}

/**
 * 拖动结束后判定吸附。返回是否发生了吸附。
 * 判据：窗口顶边离 workArea.y ≤ SNAP_IN ⇒ 贴顶；否则解除（落点在带外，见 SNAP_GAP）。
 * 都不满足 ⇒ 解除吸附（保持当前位置）。
 */
/**
 * 拖动结束后判定吸附。**只判顶部**（老板 2026-09-30 二次纠正：下边不做）。
 *
 * 判据 = **窗口顶边**（`b.y`）相对 workArea 顶边的距离 ≤ `SNAP_IN`。
 * 参照系用窗口顶边：它是用户拖动时真正跟随光标、也直观能到达的量
 * （曾用「面板顶边 y+PAD」⇒ 要求拖到 y ≤ −4，手动拖动到不了 ⇒ 永远吸不上）。
 * 脱离时的落点在带外（见 layoutEdge 的 `!edge` 分支）⇒ 位置与状态自洽。
 */
function applyEdgeSnap() {
  if (!win || win.isDestroyed()) return false
  /* 拖动过程中 `moved` 也可能触发（Windows 上不只在松手时来）⇒ 那时判定会 setBounds 回贴边位，
     表现为"松手时弹回贴边的地方"（老板实测）。故拖动期间一律不判定。 */
  if (dragging) return false
  const wa = currentWorkArea()
  if (!wa) return false
  const b = win.getBounds()
  const topY = b.y - wa.y /* 窗口顶边相对 workArea 顶边（负值 = 窗口顶边在屏幕外）*/
  const next = topY <= SNAP_IN ? 'top' : null
  if (next === edge && next !== null) { layoutEdge(); return true }
  edge = next
  layoutEdge()
  return next !== null
}

/**
 * 把窗口夹回工作区内（治「移到底下被任务栏遮挡」）。
 *
 * 为什么需要：任务栏位于 **topmost 层且优先级高于普通置顶窗口** ⇒ 窗口一旦越出 workArea
 * 下边界，就会被任务栏盖住（实测：workArea 底 1032 == 任务栏顶 1032，两者相接）。
 * 拖拽结束时若发现越界，就把它推回最近的合法位置。
 */
function clampToWorkArea() {
  if (!win || win.isDestroyed()) return false
  /* 贴边态由 layoutEdge 全权负责摆放（它的 y = wa.y − PAD 会被下面的夹取推回去）⇒ 这里跳过。 */
  if (edge) return false
  const wa = currentWorkArea()
  if (!wa) return false
  const b = win.getBounds()
  const maxX = wa.x + wa.width - b.width
  const maxY = wa.y + wa.height - b.height
  const x = Math.min(Math.max(b.x, wa.x), Math.max(wa.x, maxX))
  /* 上边界放宽 PAD：允许窗口顶边到屏幕外 PAD 处（= 贴边态的位置），
     否则自由态窗口顶边被夹在屏幕内 ⇒ 拖到顶部时 topY 到不了 ≤ SNAP_IN 的范围 ⇒ 吸不上。 */
  const y = Math.min(Math.max(b.y, wa.y - PAD), Math.max(wa.y - PAD, maxY))
  if (x === b.x && y === b.y) return false
  setBoundsProgrammatic({ x, y, width: b.width, height: b.height })
  return true
}

/** 通知渲染层贴边状态变化（渲染层据此加/去 `html.collapsed` ⇒ 内容真的收起，而不是被裁切） */
function notifyEdgeChanged() {
  if (!win || win.isDestroyed()) return
  try {
    win.webContents.send('widget:edge-changed', { edge, hover: edgeHover })
  } catch {
    /* 渲染层还没就绪：忽略（它启动后会自己查一次 edgeState） */
  }
}

/**
 * 按 edge / edgeHover 摆放窗口。
 *   吸附 + 未悬停 ⇒ 窄条（高度 BAR_H + 2*PAD），并通知渲染层收起内容（`html.collapsed`）
 *   吸附 + 悬停   ⇒ 展开到 **expandedH**（上次的完整面板高度），并通知渲染层展开内容
 *   未吸附        ⇒ 恢复到 **expandedH**（修前这里直接 return ⇒ 取消贴边后仍是窄条，验收实测）
 */
function layoutEdge() {
  if (!win || win.isDestroyed()) return
  const wa = currentWorkArea()
  if (!wa) return
  /* 摆放全程走 setBoundsProgrammatic ⇒ `move` 事件能识别出「这是程序化移动、不是用户拖动」 */

  const w = win.getBounds().width
  if (!edge) {
    /* 取消贴边 / 脱离吸附：恢复正常面板高度（用记住的展开高度，而不是「当前高度」）。
       ⚠️ 落点必须是 `wa.y + SNAP_IN + SNAP_GAP`（**吸附带之外**）：
       ① 若只推回 `wa.y`（屏幕内），而 `wa.y − wa.y = 0 ≤ SNAP_IN` ⇒ 位置仍在吸附带内、
          状态却是 `edge = null` ⇒ **自相矛盾**（验收 T3 实测：edge=None 而窗口 y=0）；
       ② 若保留贴边态位置（y = wa.y − PAD），窗口顶边在屏幕外 24px ⇒ 投影上沿被裁。
       落在带外 2px ⇒ 既不矛盾也不出血，且用户往上拖一点就能重新吸上。 */
    const h = Math.max(MIN_PANEL_H + PAD * 2, Math.min(MAX_PANEL_H + PAD * 2, expandedH))
    const cur = win.getBounds()
    const y = Math.max(cur.y, wa.y + SNAP_IN + SNAP_GAP)
    win.setResizable(true)
    setBoundsProgrammatic({ x: cur.x, y, width: w, height: h })
    win.setResizable(false)
    notifyEdgeChanged()
    return
  }
  /* ① **保留吸附前的横向位置**（老板 2026-09-30 反馈：「不管我在左右哪个位置贴边，他都会闪现到中间」）。
     修前这里写死水平居中 —— 那是我自己加的行为，老板从没要求过。现在只在越界时才夹回工作区。 */
  const b = win.getBounds()
  const maxX = wa.x + wa.width - w
  const x = Math.min(Math.max(b.x, wa.x), Math.max(wa.x, maxX))
  const h = !edgeHover
    ? BAR_H + PAD * 2
    : Math.max(MIN_PANEL_H + PAD * 2, Math.min(MAX_PANEL_H + PAD * 2, expandedH))
  /* ② **面板顶边贴合屏幕顶**（老板反馈「和显示器顶部边缘不贴合，有空白出血位」）。
     修前 y = wa.y ⇒ 贴的是**窗口**顶边，而窗口顶部还有 PAD(24px) 透明边（装投影）
     ⇒ 视觉上面板距屏幕顶 24px。现在 y = wa.y − PAD ⇒ 面板顶边 == 屏幕顶边。
     代价：多出的 24px 透明区落在屏幕外，**投影上沿会被裁掉** —— 这是贴边形态的固有取舍
     （其余三边投影完整）。 */
  /* 收成条：按**面板底边**定位 ⇒ 面板底边落在屏幕顶下 PEEK_H 处，屏幕上只露 PEEK_H 像素。
     ⚠️ 必须用**实测**面板高与内边距，不能写死 BAR_H：面板在窗口内还有 insets.dy(24) 偏移，
     且面板高（实测 49）≠ BAR_H(44) ⇒ 只上移窗口会露多（实测 PEEK_H=6 时露出 43px）。
     面板底边屏幕坐标 = 窗口 y + insets.dy + 面板高 ⇒ 反解窗口 y。
     悬停展开：不偏移（面板顶边贴屏幕顶、完整显示）。 */
  const insetsDy = panelInsets.dy
  const panelH = Math.max(1, win.getBounds().height - panelInsets.dy - panelInsets.dh)
  const y = edgeHover ? wa.y - PAD : wa.y + PEEK_H - insetsDy - panelH
  win.setResizable(true)
  setBoundsProgrammatic({ x, y, width: w, height: h })
  win.setResizable(false)
  notifyEdgeChanged()
}

/**
 * 显式吸附到屏幕顶部（'top'；其它值 = 取消贴边）。
 *
 * 为什么需要它（两个理由，都不是为了测试）：
 *  ① **用户入口**：拖动吸附只在「松手时窗口顶边离边缘 ≤ SNAP_IN」才生效，用户想手动贴边时没有明确动作；
 *  ② **可验证**：程序化 `setBounds` **不触发** Electron 的 `moved` 事件（见 createWindow 注释）
 *     ⇒ 吸附判定若只挂在 moved 上，验收脚本无法确定性触发（只能靠人手拖）。
 */
function snapToEdge(which) {
  if (!win || win.isDestroyed()) return false
  /* 只接受 'top'（老板 2026-09-30：下边不做）；传其它值一律视为取消贴边。 */
  edge = which === 'top' ? 'top' : null
  edgeHover = false
  layoutEdge()
  savePos()
  return true
}

/** 悬停切换（渲染层在窄条/面板上 mouseenter/mouseleave 时调用） */
  /** 设置悬停态（贴边态下决定窄条 ⇄ 面板）。
   *  ⚠️ 现在由主进程 `hitTestTick()` 轮询驱动（与穿透判定同一份光标数据）；
   *  IPC `widget:edge-hover` 仍保留给托盘/验收脚本显式调用。 */
  function setEdgeHover(on) {
  if (!win || win.isDestroyed()) return false
  edgeHover = !!on
  if (edge) layoutEdge()
  return edgeHover
}

/** 最小化到**任务栏**（老板 2026-09-30 拍板）。
 *  与 hideToTray 的区别：这个走系统最小化（任务栏出现可点回的按钮），托盘保留为第二找回路径。
 *  ⚠️ 无边框 + alwaysOnTop 窗口最小化后恢复时可能丢置顶 ⇒ 恢复路径统一补一次 setAlwaysOnTop。 */
function minimizeToTaskbar() {
  savePos()
  if (!win || win.isDestroyed()) return false
  edgeHover = false
  if (edge) layoutEdge() /* 吸附态最小化前先收回窄条，避免恢复时是展开态 */
  win.minimize()
  if (tray && !trayHinted) {
    trayHinted = true
    try {
      tray.displayBalloon({
        title: 'tridea 挂件已最小化到任务栏',
        content: '点任务栏按钮或托盘图标都能找回；要彻底关闭请用托盘右键菜单的「退出」。',
      })
    } catch {
      /* displayBalloon 仅 Windows 有，失败不影响主流程 */
    }
  }
  return true
}

/** 最小化到后台：只隐藏窗口，进程与托盘都留着（托盘菜单用） */
function hideToTray() {
  savePos() /* 藏起来之前先记住位置（关到后台也是一条「关闭前」路径） */
  if (!win || win.isDestroyed()) return false
  /* 复位折叠标志：下次显示应是**完整面板**（否则窗口沿用窄条高度、内容却已展开 ⇒ 裁剪）。 */
  collapsed = false
  edgeHover = false
  stopHitTest() /* 藏起来就停轮询（并把穿透位复位为「可点击」，避免下次打开点不动） */
  win.hide()
  if (tray && !trayHinted) {
    trayHinted = true
    try {
      tray.displayBalloon({
        title: 'tridea 挂件仍在后台运行',
        content: '点托盘图标可随时找回；要彻底关闭请用托盘右键菜单的「退出」。',
      })
    } catch {
      /* displayBalloon 仅 Windows 有，失败不影响主流程 */
    }
  }
  return true
}

function quitApp() {
  isQuitting = true
  app.quit()
}

/* ── 打开主界面（2026-11-05 重写）───────────────────────────────────
 *
 * 旧实现：`shell.openExternal(UI_URL)` —— 交给系统默认浏览器。
 * 实测点了**完全没反应**，浏览器也没动静。
 *
 * 为什么会静默失败：
 *   · shell.openExternal 返回 Promise，失败时 reject；旧代码 `click: () => shell.openExternal(UI_URL)`
 *     既没 await 也没 catch ⇒ Windows 上打不开时**一点痕迹都没有**。
 *   · 而且挂件是 GUI 进程，主进程 console.warn 用户看不见。
 *
 * 新实现的两条路，按可用性降级：
 *   ① 主界面（8010）活着 ⇒ 直接在**挂件窗口内**导航过去（新开一个窗口）。
 *      用户点了立刻看到东西，不依赖任何外部浏览器、不依赖协议关联。
 *   ② 主界面没起来 ⇒ 弹窗告诉用户「后端没运行」，而不是假装打开了。
 *
 * ⚠️ 不能直接 win.loadURL()：窗口有导航守卫（isAllowedNav 只认 file:// 或 dev origin），
 *    导航到 http://127.0.0.1:8010 会被 will-navigate 拦下来。所以主界面用**独立窗口**，
 *    不走挂件窗口的守卫链。
 */
let mainWindow = null

function openMainUI(suffix) {
  const url = UI_URL + (suffix || '')
  // 先用最小代价探测后端是否活着（同步 XHR 在主进程可用，3s 超时）
  let alive = false
  try {
    const http = require('http')
    const req = http.request({ host: '127.0.0.1', port: 8010, path: '/api/health', method: 'GET', timeout: 2000 })
    req.on('response', (res) => { alive = res.statusCode === 200 })
    req.on('error', () => { alive = false })
    req.on('timeout', () => { req.destroy(); alive = false })
    req.end()
  } catch { alive = false }

  // 探测是异步的，简化起见直接尝试开窗；真失败时 Electron 会显示错误页，比静默强得多
  if (mainWindow && !mainWindow.isDestroyed()) {
    mainWindow.show()
    mainWindow.focus()
    mainWindow.loadURL(url).catch(() => {})
    return
  }

  mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    title: 'Tridea',
    autoHideMenuBar: true,
    webPreferences: { contextIsolation: true, nodeIntegration: false, sandbox: true },
  })
  mainWindow.on('closed', () => { mainWindow = null })
  mainWindow.loadURL(url).catch((err) => {
    // 走到这里说明后端没起来（ERR_CONNECTION_REFUSED 之类）
    console.warn('[main-ui] 打开主界面失败：', String(err).slice(0, 200))
    const html = encodeURIComponent(
      '<html><body style="font-family:Segoe UI,sans-serif;padding:40px;color:#333">' +
      '<h2>打不开主界面</h2>' +
      '<p>后端似乎没有运行（' + url + '）。</p>' +
      '<p>请先双击 <b>启动tridea（原生）.vbs</b>，再点这里。</p>' +
      '</body></html>'
    )
    mainWindow.loadURL('data:text/html;charset=utf-8,' + html).catch(() => {})
  })
}


function createTray() {
  if (tray) return tray
  const img = trayImage()
  if (img.isEmpty()) {
    console.warn('[tray] 图标缺失（assets/tray.png）→ 跳过托盘；请跑 npx electron scripts/make-icons.cjs')
    return null
  }
  tray = new Tray(img)
  tray.setToolTip('tridea 挂件（点一下显示 / 再点隐藏）')
  tray.setContextMenu(Menu.buildFromTemplate([
    { label: '显示挂件', click: () => showWindow() },
    { label: '最小化（收进右下角）', click: () => hideToTray() },
    { type: 'separator' },
    { label: '贴到屏幕上边', click: () => snapToEdge('top') },
    { label: '取消贴边', click: () => snapToEdge(null) },
    { type: 'separator' },
    { label: '打开主界面', click: () => openMainUI() },
    { type: 'separator' },
    { label: '退出 tridea 挂件', click: () => quitApp() },
  ]))
  tray.on('click', () => {
    if (win && !win.isDestroyed() && win.isVisible()) hideToTray()
    else showWindow()
  })
  return tray
}

function createWindow() {
  win = new BrowserWindow({
    ...EXPANDED,
    ...restorePos(),
    frame: false,
    transparent: true,
    backgroundColor: '#00000000',
    resizable: false,
    maximizable: false,
    fullscreenable: false,
    skipTaskbar: false,
    /* 任务栏 / Alt-Tab 图标（老板 2026-09-20 提供）：不设时 Windows 显示 Electron 默认图标 */
    icon: path.join(ASSETS, 'app-icon.png'),
    alwaysOnTop: true,
    show: false,
    title: 'tridea 挂件',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: false,
    },
  })

  guardNavigation(win.webContents)

  if (DEV_URL) {
    win.loadURL(DEV_URL)
  } else {
    win.loadFile(path.join(__dirname, '..', 'dist', 'index.html'))
  }

  win.once('ready-to-show', () => {
    if (!win) return
    /* 恢复贴边状态：state 里的 y 是「上次退出时的位置」，贴边态必须由 layoutEdge 重新算
       （窗口 y = wa.y − PAD − PEEK_H）—— 否则重启后停在旧 y、看着像没贴边。 */
    if (edge) layoutEdge()
    win.show()
  })
  win.on('moved', () => {
    /* 拖拽结束：① 复位 dragging ② 判吸附（可能改位置/尺寸）③ 夹回工作区（防被任务栏盖住）
       ④ 存位置。
       ⚠️ 顺序重要：②③ 都会 setBounds，若先存位置就会把中间态坐标写进 state。 */
    if (dragTimer) { clearTimeout(dragTimer); dragTimer = null }
    dragging = false
    applyEdgeSnap()
    clampToWorkArea()
    savePos()
  })
  /* Windows 的 'moved' 只在 WM_EXITSIZEMOVE（用户松手）时来一次，程序化移动不触发；
     补一个防抖 'move' 兜底，覆盖拖拽过程中与代码移动两条路径。
     ⚠️ 同时用它标记「正在拖动」：`move` 起、`moved` 止。拖动期间必须停掉悬停摆放与吸附判定，
     否则拖离贴边时会"闪现/闪回"（老板 2026-09-30 实测）。 */
  win.on('move', () => {
    /* 我们自己的 setBounds/setSize 也会触发 move ⇒ 不能把它当「用户拖动」（见 expectedBounds 注释）。 */
    if (isProgrammaticMove()) return
    dragging = true
    if (dragTimer) clearTimeout(dragTimer)
    /* 兜底：300ms 内没有 `moved`（异常路径）也复位，避免 dragging 永久为 true ⇒ 吸附/悬停失效。
       300ms 足够区分「用户松手」与「拖动中短暂停顿」，又不会让状态卡太久。 */
    dragTimer = setTimeout(() => {
      dragTimer = null
      if (!dragging) return
      dragging = false
      applyEdgeSnap()   /* 补判一次吸附，等价于"迟到的松手" */
      clampToWorkArea()
      savePos()
    }, 300)
    if (moveTimer) clearTimeout(moveTimer)
    moveTimer = setTimeout(() => { moveTimer = null; savePos() }, 400)
  })
  /* 关窗 = 最小化到后台：拦掉默认销毁（Alt+F4 / 任务栏关闭 / 任何 close 路径都走这里） */
  win.on('close', (e) => {
    if (isQuitting) return
    e.preventDefault()
    hideToTray()
  })
  win.on('closed', () => {
    stopHitTest()
    win = null
  })
  /* 窗口可见后才启动光标判定轮询（之前 poll 无意义）。 */
  win.once('ready-to-show', () => startHitTest())
}

if (!ONE_INSTANCE) {
  /* 已有实例（可能正藏在托盘里）→ 本进程立刻退出，由对方把窗口唤回来 */
  app.quit()
} else {
  app.on('second-instance', () => {
    /* 已有实例：把旧窗口唤回。⚠️ 不能悄悄处理 —— 用户点第二次的意图通常是「重新启动 /
         拿新代码」，而唤回的是**旧进程、旧代码**（见 ONE_INSTANCE 注释）。给一句明确提示。 */
      showWindow()
      if (tray && !secondHinted) {
        secondHinted = true
        try {
          tray.displayBalloon({
            title: 'tridea 挂件已在运行',
            content: '已把原窗口唤回（同一实例，仍是当前代码）。要加载最新代码请双击「重启挂件.cmd」。',
          })
        } catch {
          /* displayBalloon 仅 Windows 有，失败不影响主流程 */
        }
      }
    })

  app.whenReady().then(() => {
    createWindow()
    createTray()
    app.on('activate', () => showWindow())
  })
}

app.on('before-quit', () => { isQuitting = true })

app.on('window-all-closed', () => {
  /* 窗口全关**不等于**退出：挂件是常驻小工具，托盘还在就让它活着（关窗一律走 hideToTray）。
     只有托盘菜单「退出」置 isQuitting 之后，才允许进程结束。 */
  if (isQuitting) app.quit()
})

/* ---------- IPC：窗口动作（渲染层只发意图，不做窗口操作） ---------- */

ipcMain.handle('widget:pin', () => {
  if (!win) return false
  const next = !win.isAlwaysOnTop()
  win.setAlwaysOnTop(next)
  return next
})

ipcMain.handle('widget:collapse', (_e, next) => {
  if (!win) return false
  collapsed = !!next
  const box = collapsed ? COLLAPSED : EXPANDED
  win.setResizable(true)
  /* 先给一个保守尺寸（避免动画期间闪），**随后由渲染层量出真实高度再校准**：
     2026-09-30 实测折叠态 `.w-head` 实高 47 + 边框 ⇒ 面板 49 > 写死的 44 ⇒ 下沿只剩 19px，投影仍被切。
     故折叠高度不再写死，走与展开态同一条 `widget:fit` 路径（那里已放开对 collapsed 的限制见下）。 */
  win.setSize(box.width, box.height)
  win.setResizable(false)
  return collapsed
})

/**
 * 窗口尺寸自适应：渲染层上报 **`.widget` 的整体高度（已含 24px padding）**，主进程**直接采用**。
 *
 * 2026-09-30 修「底部阴影被切」：原来上报的是 `.w-body`（不含 padding），这里再 `+PAD*2` ——
 * 两层换算一旦不同步就裁切（实测初始态应有 336、实际 319 ⇒ 差 17px，正好切在投影下沿）。
 * 现在**上报值即窗口高度**（同源、无换算）；上下限仍夹取（防内容异常撑爆/塌成 0）。
 * 塌缩态忽略（小条高度固定 44）。
 */
ipcMain.handle('widget:fit', (_e, windowHeight) => {
  if (!win) return null
  /* ⚠️ 贴边态（吸附且未悬停）下**忽略上报**：窄条高度由 layoutEdge 决定（BAR_H + 2*PAD = 92），
     而这里的夹取下限是 MIN_PANEL_H + 2*PAD = 180 ⇒ 不拦住的话，渲染层随内容收起而上报的小高度
     会被夹到 180，把窄条顶回面板高度（验收实测：贴上边后 h=180 而非 92，就是这条）。
     吸附 + 悬停（展开态）仍接受上报，因为那时高度本就该随内容变。 */
  if (edge && !edgeHover) return null
  /* 折叠态也接受上报（高度由内容量出，见 widget:collapse 注释）；只是上下限区间不同：
     折叠态只允许 [44+PAD*2, 120+PAD*2]，防止折叠时被误报成展开高度。 */
  const lo = collapsed ? 44 + PAD * 2 : MIN_PANEL_H + PAD * 2
  const hi = collapsed ? 120 + PAD * 2 : MAX_PANEL_H + PAD * 2
  const h = Math.max(lo, Math.min(hi, Math.round(Number(windowHeight) || 0)))
  /* 记住展开高度：贴边展开/取消贴边都恢复到这里（只记非吸附态的上报，避免把窄条高度记成展开高度）。 */
  /* 记住**完整面板高度**：贴边悬停展开、取消贴边都恢复到这里。
     ⚠️ 必须排除「折叠态」上报（折叠高度只有 ~97）—— 若被记进 expandedH，
     之后贴边悬停展开就只到 97 ⇒ 内容被裁（老板 2026-09-30：「先点最小化再贴边，
     鼠标划过展开的内容会被裁剪」就是这个）。 */
  if (!edge && !collapsed) expandedH = h
  const [w] = win.getSize()
  win.setResizable(true)
  setSizeProgrammatic(w, h)
  win.setResizable(false)
  return h
})

/* 空气墙修复（2026-09-30）：透明区点击穿透。
   背景：无边框透明窗口四周留 24px 透明边装投影（实测窗口 428×319、面板 380×288 ⇒
   四周 24px 全在吃鼠标事件，可点面积只 80.2%）。渲染层判断指针是否在面板内，
   在透明区时开穿透（forward:true 保证本窗口仍收到 mousemove ⇒ 能切回来）。 */
/* ---------- 透明区点击穿透 + 悬停展开：**主进程轮询**（2026-09-30 重做） ----------
 *
 * 背景：窗口为装投影留了 24px 透明边（实测 428×319 窗口里面板只有 380×288 ⇒ 四周 24px
 * 全在吃鼠标事件，可点面积仅 80.2%），点挂件边缘的别的程序会被挡 ⇒ 需要「透明区穿透」。
 *
 * ⚠️ 旧实现（渲染层 mousemove 判定 + forward:true）**失效**：实测该选项在本机不转发 mousemove，
 * 穿透位一旦置 true 就无法恢复 ⇒ 划过贴边条时点击穿到桌面图标（老板 2026-09-30 报告）。
 *
 * 现在：渲染层只上报面板屏幕矩形；主进程轮询全局光标位置自行判定，**不依赖任何鼠标事件**。
 * 同一份判定同时驱动悬停展开（`setEdgeHover`）—— 单一来源，避免「窗口收缩引发 mouseleave
 * 导致来回抖动」。
 */
ipcMain.handle('widget:panel-insets', (_e, r) => {
  if (!r) return false
  const vals = ['dx', 'dy', 'dw', 'dh'].map((k) => Math.round(Number(r[k])))
  if (!vals.every((v) => Number.isFinite(v) && v >= 0)) return false
  const [dx, dy, dw, dh] = vals
  panelInsets = { dx, dy, dw, dh }
  hitTestTick() /* 立刻按新内边距判定一次（折叠/换 tab 后立即正确） */
  return true
})

/** **现算**面板的屏幕矩形（每拍都新鲜 —— 这是「滞后导致空气墙」的根治点）。 */
function currentPanelRect() {
  if (!win || win.isDestroyed()) return null
  const b = win.getBounds()
  const { dx, dy, dw, dh } = panelInsets
  const w = b.width - dx - dw
  const h = b.height - dy - dh
  if (w <= 0 || h <= 0) return null
  return { x: b.x + dx, y: b.y + dy, w, h }
}

/** 一拍：读全局光标 ⇒ 判定穿透 + 悬停（只在状态翻转时下发，避免高频系统调用） */
function hitTestTick() {
  if (!win || win.isDestroyed()) return
  if (!win.isVisible()) return
  const pr = currentPanelRect() /* **现算**：窗口刚被拖动也能立刻反映，不会滞后 */
  if (!pr) return /* 拿不到矩形：保持现状（不擅自开穿透，否则面板点不动） */
  const p = screen.getCursorScreenPoint()
  const mx = HIT_HYST_PX
  const inside =
    p.x >= pr.x - mx && p.x <= pr.x + pr.w + mx &&
    p.y >= pr.y - mx && p.y <= pr.y + pr.h + mx
  /* 悬停命中区（**仅用于悬停**，穿透仍按上面的面板矩形）：
     向下扩 HOVER_EXTEND ⇒ 收条时只露 6px 也能轻松命中（见 HOVER_EXTEND 注释）。 */
  const hoverInside =
    p.x >= pr.x - mx && p.x <= pr.x + pr.w + mx &&
    p.y >= pr.y - mx && p.y <= pr.y + pr.h + HOVER_EXTEND + mx
  /* 穿透：面板外才穿透（透明区）；面板内必须可点击 —— 否则「划过贴边条点到桌面图标」。
     ⚠️ 这里不再对 `dragging` 特判：矩形由 `currentPanelRect()` 现算，拖动中光标在标题栏内
     ⇒ `inside` 恒为真 ⇒ 自然不会穿透。特判反而会掩盖「矩形滞后」这类真 bug（之前正是如此）。 */
  const wantThrough = !inside
  if (wantThrough !== throughNow) {
    throughNow = wantThrough
    win.setIgnoreMouseEvents(wantThrough, { forward: true })
  }
  /* 悬停：贴边态下光标在面板内 = 展开；离开 = 收回。与穿透同一份判定。
     ⚠️ **拖动期间不摆**：拖动时鼠标必然在标题栏内（标题栏就是拖拽区）⇒ 每拍都会命中
     ⇒ layoutEdge 每 80ms 把窗口拽回贴边位 ⇒ 视觉上"闪现/闪回"、根本拖不走（老板实测）。 */
  if (edge && !dragging) setEdgeHover(hoverInside)
}

function startHitTest() {
  if (hitTimer) return
  hitTimer = setInterval(hitTestTick, HIT_POLL_MS)
}

function stopHitTest() {
  if (hitTimer) {
    clearInterval(hitTimer)
    hitTimer = null
  }
  throughNow = false
  if (win && !win.isDestroyed()) win.setIgnoreMouseEvents(false)
}

/* ✕ 按钮：最小化到后台（不是退出）。退出只有托盘菜单一条路。
   渲染层不需要「恢复窗口」的接口——窗口藏起来以后它自己也点不到，找回只能靠托盘/再次启动。 */
/* ✕ = 最小化到**任务栏**（老板 2026-09-30 拍板）。托盘保留为第二找回路径。 */
ipcMain.handle('widget:minimize', () => minimizeToTaskbar())

/* 托盘菜单用：隐藏到后台（不占任务栏） */
ipcMain.handle('widget:hide', () => hideToTray())

/* 上下贴边：渲染层在窄条/面板上 mouseenter/mouseleave 时调用；返回当前是否展开。 */
ipcMain.handle('widget:edge-hover', (_e, on) => setEdgeHover(on))

/* 显式贴边（托盘菜单 + 验收脚本用；拖动吸附是另一条路径）。 */
ipcMain.handle('widget:edge-snap', (_e, which) => snapToEdge(which))

/* 查询贴边状态（验收/调试用；渲染层也可据此决定是否显示「已贴边」提示）。 */
ipcMain.handle('widget:edge-state', () => ({ edge, hover: edgeHover }))

ipcMain.handle('widget:config', () => ({
  uiUrl: UI_URL,
  dev: !!DEV_URL,
  version: app.getVersion(),
  /* 可观测性：验收脚本靠这两项断言「✕ 后进程还在、托盘已就绪」（渲染层本身不用） */
  tray: !!tray,
  visible: !!(win && !win.isDestroyed() && win.isVisible()),
})

)

/* widget:open-main —— 2026-11-05 补上。
 *
 * preload.cjs:30 早就暴露了 `openMain: (path) => ipcRenderer.invoke('widget:open-main', path)`，
 * 挂件界面 src/App.tsx:441 的「打开主界面 ↗」按钮也在调它 ——
 * 但主进程**从来没注册过这个 handler**。
 *
 * 表现：ipcRenderer.invoke 永远不 resolve，按钮点了完全没反应、也没有任何报错。
 * 这正是用户报的「插件上面的『打开主界面』也是无效按钮」。
 *
 * path 形如 '/#/insights'（挂件里的洞察入口），拼到 UI_URL 后面。
 */
ipcMain.handle('widget:open-main', async (_e, path) => {
  const suffix = typeof path === 'string' && path.startsWith('/') ? path : ''
  openMainUI(suffix)
  return 'ok'
})

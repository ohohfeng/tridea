/**
 * T-50 W1：preload —— 只暴露窄接口给渲染层（contextIsolation 开、nodeIntegration 关）。
 * 渲染层拿到的 window.widget 仅这几个方法，不碰 Node/fs/ipcRenderer 本体。
 */
const { contextBridge, ipcRenderer } = require('electron')

contextBridge.exposeInMainWorld('widget', {
  /* 透明区点击穿透 + 悬停（2026-09-30 三次重做）：渲染层只**上报面板相对窗口的内边距**
     （`dx/dy/dw/dh`），屏幕矩形由主进程用 `win.getBounds()` **现算** —— 见 main.cjs 的
     panel-insets 段注释。为什么不上报屏幕矩形：渲染层坐标**会滞后**（窗口拖走后仍停在旧位置）
     ⇒ 光标在面板内却被判成「面板外」⇒ 开穿透 ⇒ 空气墙 + 抓不住。 */
  panelInsets: (r) => ipcRenderer.invoke('widget:panel-insets', r),
  pin: () => ipcRenderer.invoke('widget:pin'),
  collapse: (collapsed) => ipcRenderer.invoke('widget:collapse', collapsed),
  fit: (panelHeight) => ipcRenderer.invoke('widget:fit', panelHeight),
  /* ✕ = 最小化到任务栏（老板 2026-09-30）；hide 仍是「隐藏到后台」，托盘菜单用。 */
  minimize: () => ipcRenderer.invoke('widget:minimize'),
  hide: () => ipcRenderer.invoke('widget:hide'),
  /* 上下贴边：悬停展开/收回（窄条 ⇄ 面板）。 */
  edgeHover: (on) => ipcRenderer.invoke('widget:edge-hover', !!on),
  edgeState: () => ipcRenderer.invoke('widget:edge-state'),
  /* 显式贴边（'top' | 'bottom' | null）；拖动吸附是另一条路径。 */
  edgeSnap: (which) => ipcRenderer.invoke('widget:edge-snap', which),
  /* 贴边状态变化推送（主进程 → 渲染层）：渲染层据此收起/展开内容。 */
  onEdgeChanged: (cb) => {
    const h = (_e, st) => cb(st)
    ipcRenderer.on('widget:edge-changed', h)
    return () => ipcRenderer.removeListener('widget:edge-changed', h)
  },
  openMain: (path) => ipcRenderer.invoke('widget:open-main', path),
  config: () => ipcRenderer.invoke('widget:config'),
})

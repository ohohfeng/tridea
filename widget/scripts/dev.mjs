/**
 * T-50 W1：开发启动器 —— 先起 vite（5173，strictPort），端口就绪后起 Electron。
 * 自写替代 concurrently/wait-on，零额外依赖（少两个包，少两处版本漂移）。
 * Electron 退出后一并收掉 vite，避免残留进程占端口。
 */
import { spawn } from 'node:child_process'
import net from 'node:net'
import process from 'node:process'

const PORT = 5173
const HOST = '127.0.0.1'
const npmCmd = process.platform === 'win32' ? 'npx.cmd' : 'npx'

function waitPort(port, host, timeoutMs = 60000) {
  const started = Date.now()
  return new Promise((resolve, reject) => {
    const tryOnce = () => {
      const sock = net.connect({ port, host })
      sock.once('connect', () => { sock.destroy(); resolve(true) })
      sock.once('error', () => {
        sock.destroy()
        if (Date.now() - started > timeoutMs) reject(new Error(`vite 端口 ${port} 超时未就绪`))
        else setTimeout(tryOnce, 250)
      })
    }
    tryOnce()
  })
}

const vite = spawn(npmCmd, ['vite', '--port', String(PORT), '--strictPort'], {
  stdio: 'inherit',
  shell: process.platform === 'win32',
})

let electron = null
const shutdown = (code = 0) => {
  if (electron && !electron.killed) electron.kill()
  if (!vite.killed) vite.kill()
  process.exit(code)
}

process.on('SIGINT', () => shutdown(0))
process.on('SIGTERM', () => shutdown(0))
vite.on('exit', (code) => {
  if (!electron) {
    /* 端口被占多半是「挂件已在后台运行」（关窗只是最小化到托盘）—— 直接指路，别让人以为坏了 */
    if (code !== 0) {
      console.error(`[dev] vite 退出（code ${code}）：${PORT} 可能已被占用 —— 挂件也许正在后台运行。`)
      console.error('[dev] 先点系统托盘里的 tridea 图标找回窗口；确实要重开，就用托盘右键菜单「退出」后再跑本命令。')
    }
    shutdown(code ?? 0)
  }
})

waitPort(PORT, HOST)
  .then(() => {
    electron = spawn(npmCmd, ['electron', '.'], {
      stdio: 'inherit',
      shell: process.platform === 'win32',
      env: { ...process.env, VITE_DEV_SERVER_URL: `http://${HOST}:${PORT}` },
    })
    electron.on('exit', (code) => shutdown(code ?? 0))
  })
  .catch((err) => { console.error('[dev]', err.message); shutdown(1) })

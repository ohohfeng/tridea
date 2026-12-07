/**
 * 图标资产派生：从 assets/app-icon.png（老板提供）生成托盘尺寸。
 *
 * 为什么用 Electron 的 nativeImage 而不是 sharp / ImageMagick：
 *   挂件本身带 electron，nativeImage.resize 就是运行时真正渲染托盘的同一套实现，
 *   零新依赖、零版本漂移（本机也没有 ImageMagick / PIL）。
 *
 * 用法：cd widget && npx electron scripts/make-icons.cjs
 */
const { app, nativeImage } = require('electron')
const fs = require('node:fs')
const path = require('node:path')

const ASSETS = path.join(__dirname, '..', 'assets')
const SRC = path.join(ASSETS, 'app-icon.png')

const src = nativeImage.createFromPath(SRC)
if (src.isEmpty()) {
  console.error('[icons] 源图读不出：' + SRC)
  app.exit(1)
}
const size = src.getSize()
console.log('[icons] 源图 ' + size.width + 'x' + size.height)

for (const [name, px] of [['tray.png', 32], ['maintainer@example.test', 64]]) {
  const img = src.resize({ width: px, height: px, quality: 'best' })
  const out = img.toPNG()
  fs.writeFileSync(path.join(ASSETS, name), out)
  console.log('[icons] 写出 ' + name + ' ' + px + 'x' + px + ' (' + out.length + ' 字节)')
}
app.quit()

/** 已弃用（2026-09-20）：托盘图标改为从 assets/app-icon.png（老板提供的图）派生，
 *  见 README「图标怎么来的」+ scripts/make-icons.cjs。
 *  ⚠️ 不要再跑本脚本——它会把 assets/tray*.png 覆盖回代码画的旧图形。
 */
/**
 * 生成托盘图标（T-50 W2）：`node scripts/make-tray-icon.mjs`
 *
 * 为什么自己写编码器：托盘图标在 Windows 上必须是位图（Electron 的 nativeImage **不支持 SVG**），
 * 而工程里没有任何图像库、也不该为此加依赖。PNG 编码本身只需要 zlib（Node 内置）+ CRC32，
 * 于是这里手写一个 12 行编码器，把品牌图形（与 public/favicon.svg 同款：135° 渐变圆角方块 + 白 T）
 * 逐像素画出来。好处是**图标是代码生成的**——改配色只改这个脚本，不用去 P 图。
 *
 * 产物：assets/tray.png（32×32，Windows 托盘基准）+ assets/maintainer@example.test（64×64，高 DPI）
 */
import { deflateSync } from 'node:zlib'
import { writeFileSync, mkdirSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')

/* ---------- 品牌几何（坐标系 64×64，与 public/favicon.svg 一一对应） ---------- */
const BRAND = [
  [0x00, '#F7C5CC'], // 0%   pink
  [0.60, '#A0C4E2'], // 60%  sky
  [1.00, '#D5C6E0'], // 100% taro
]
const ROUND_R = 16 // 圆角半径（64 空间）
const T_BAR = { x0: 16, x1: 48, y0: 18, y1: 24.5 } // T 横笔
const T_STEM = { x0: 28.75, x1: 35.25, y0: 18, y1: 46 } // T 竖笔
const SS = 4 // 每个像素 4×4 超采样 → 圆角/斜边有抗锯齿

const hex = (h) => [parseInt(h.slice(1, 3), 16), parseInt(h.slice(3, 5), 16), parseInt(h.slice(5, 7), 16)]

/** 135° 线性渐变取色（t=0 左上 → t=1 右下） */
function gradient(t) {
  for (let i = 1; i < BRAND.length; i++) {
    const [p1, c1] = BRAND[i]
    if (t <= p1) {
      const [p0, c0] = BRAND[i - 1]
      const k = p1 === p0 ? 0 : (t - p0) / (p1 - p0)
      const a = hex(c0)
      const b = hex(c1)
      return [0, 1, 2].map((j) => Math.round(a[j] + (b[j] - a[j]) * k))
    }
  }
  return hex(BRAND[BRAND.length - 1][1])
}

const inRect = (x, y) => x >= 0 && y >= 0 && x <= 64 && y <= 64
/** 圆角方块内部判定（x,y ∈ [0,64)） */
function inRounded(x, y) {
  if (!inRect(x, y)) return false
  const cx = Math.min(Math.max(x, ROUND_R), 64 - ROUND_R)
  const cy = Math.min(Math.max(y, ROUND_R), 64 - ROUND_R)
  const dx = x - cx
  const dy = y - cy
  return dx * dx + dy * dy <= ROUND_R * ROUND_R
}
const inShape = (s, x, y) => x >= s.x0 && x <= s.x1 && y >= s.y0 && y <= s.y1

/** 画一张 size×size 的 RGBA 位图 */
function render(size) {
  const k = 64 / size // 一个像素 = k 个 64 空间单位
  const px = Buffer.alloc(size * size * 4)
  for (let y = 0; y < size; y++) {
    for (let x = 0; x < size; x++) {
      let r = 0
      let g = 0
      let b = 0
      let a = 0
      for (let sy = 0; sy < SS; sy++) {
        for (let sx = 0; sx < SS; sx++) {
          const ux = (x + (sx + 0.5) / SS) * k
          const uy = (y + (sy + 0.5) / SS) * k
          if (!inRounded(ux, uy)) continue
          a += 1
          if (inShape(T_BAR, ux, uy) || inShape(T_STEM, ux, uy)) {
            r += 255; g += 255; b += 255 // 白 T
          } else {
            const c = gradient(((ux / 64) + (uy / 64)) / 2)
            r += c[0]; g += c[1]; b += c[2]
          }
        }
      }
      const n = SS * SS
      const cov = a / n
      const i = (y * size + x) * 4
      // 颜色按覆盖它的子样本数平均；alpha 用覆盖率（边缘半透明 → 各主题下都干净）
      const cn = a || 1
      px[i] = Math.round(r / cn)
      px[i + 1] = Math.round(g / cn)
      px[i + 2] = Math.round(b / cn)
      px[i + 3] = Math.round(cov * 255)
    }
  }
  return px
}

/* ---------- PNG 编码（RGBA8，filter 0） ---------- */
const CRC_TABLE = (() => {
  const t = new Int32Array(256)
  for (let n = 0; n < 256; n++) {
    let c = n
    for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1
    t[n] = c
  }
  return t
})()
const crc32 = (buf) => {
  let c = 0xffffffff
  for (const byte of buf) c = CRC_TABLE[(c ^ byte) & 0xff] ^ (c >>> 8)
  return (c ^ 0xffffffff) >>> 0
}
function chunk(type, data) {
  const len = Buffer.alloc(4)
  len.writeUInt32BE(data.length)
  const body = Buffer.concat([Buffer.from(type, 'ascii'), data])
  const crc = Buffer.alloc(4)
  crc.writeUInt32BE(crc32(body))
  return Buffer.concat([len, body, crc])
}
function png(size, rgba) {
  const ihdr = Buffer.alloc(13)
  ihdr.writeUInt32BE(size, 0)
  ihdr.writeUInt32BE(size, 4)
  ihdr[8] = 8 // bit depth
  ihdr[9] = 6 // color type: RGBA
  const raw = Buffer.alloc(size * (size * 4 + 1))
  for (let y = 0; y < size; y++) {
    raw[y * (size * 4 + 1)] = 0 // filter: none
    rgba.copy(raw, y * (size * 4 + 1) + 1, y * size * 4, (y + 1) * size * 4)
  }
  return Buffer.concat([
    Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]),
    chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(raw, { level: 9 })),
    chunk('IEND', Buffer.alloc(0)),
  ])
}

mkdirSync(join(ROOT, 'assets'), { recursive: true })
for (const [size, name] of [[32, 'tray.png'], [64, 'maintainer@example.test']]) {
  const file = join(ROOT, 'assets', name)
  writeFileSync(file, png(size, render(size)))
  console.log(`wrote ${name}  ${size}x${size}`)
}
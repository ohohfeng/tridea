/**
 * T-50 W1：图标集 —— 内联 SVG、stroke 1.6、无 emoji（原型铁律）。
 * 路径逐字取自 docs/prototype/v4-widget-preview.html，保证视觉语言一致。
 */
import type { SVGProps } from 'react'

type P = SVGProps<SVGSVGElement> & { size?: number }

const base = (p: P) => {
  const { size = 14, ...rest } = p
  return {
    width: size,
    height: size,
    viewBox: '0 0 24 24',
    fill: 'none',
    stroke: 'currentColor',
    strokeWidth: 1.6,
    strokeLinecap: 'round' as const,
    strokeLinejoin: 'round' as const,
    ...rest,
  }
}

/* f89f78eb：锁图标（「agent 执行中」用）。路径逐字取自原型 v4-widget-preview.html:471 的锁 SVG
   （`<rect x=5 y=11 w=14 h=9 rx=2/>` + `<path d="M8 11V8a4 4 0 0 1 8 0v3"/>`）——
   与主界面 TodayPage 的 lucide `Lock` 同形，挂件零外部依赖（本文件即挂件的图标源）。 */
export const IconLock = (p: P) => (
  <svg {...base(p)}>
    <rect x="5" y="11" width="14" height="9" rx="2" />
    <path d="M8 11V8a4 4 0 0 1 8 0v3" />
  </svg>
)

export const IconBolt = (p: P) => (
  <svg {...base(p)}>
    <path d="M13 2 4 14h6l-1 8 9-12h-6l1-8z" />
  </svg>
)

export const IconCal = (p: P) => (
  <svg {...base(p)}>
    <rect x="4" y="5" width="16" height="16" rx="2.5" />
    <path d="M8 3v4M16 3v4M4 10h16M9.5 15l2 2 3.5-3.5" />
  </svg>
)

export const IconBell = (p: P) => (
  <svg {...base(p)}>
    <path d="M6 9a6 6 0 0 1 12 0c0 5 2 6 2 6H4s2-1 2-6" />
    <path d="M10 20a2.2 2.2 0 0 0 4 0" />
  </svg>
)

export const IconPin = (p: P) => (
  <svg {...base(p)}>
    <path d="M12 17v5M9 3h6l-1 6 3 3v2H7v-2l3-3-1-6z" />
  </svg>
)

export const IconMinus = (p: P) => (
  <svg {...base(p)}>
    <path d="M5 12h14" />
  </svg>
)

export const IconX = (p: P) => (
  <svg {...base(p)}>
    <path d="M6 6l12 12M18 6 6 18" />
  </svg>
)

export const IconCheck = (p: P) => (
  <svg {...base({ strokeWidth: 2.4, ...p })}>
    <path d="M4.5 12.5l5 5 10-10" />
  </svg>
)

export const IconNote = (p: P) => (
  <svg {...base(p)}>
    <path d="M12 3v9M12 3l-3 3M12 3l3 3M6 13v5a2 2 0 0 0 2 2h8a2 2 0 0 0 2-2v-5" />
  </svg>
)

export const IconTask = (p: P) => (
  <svg {...base(p)}>
    <rect x="4" y="5" width="16" height="16" rx="3" />
    <path d="M8.5 13l2.5 2.5 4.5-5" />
  </svg>
)

/** 上游更新（版本前进） */
export const IconUpgrade = (p: P) => (
  <svg {...base(p)}>
    <circle cx="12" cy="12" r="9" />
    <path d="M12 16V8M12 8l-3 3M12 8l3 3" />
  </svg>
)

/** 建议 / 优化（火花） */
export const IconSpark = (p: P) => (
  <svg {...base(p)}>
    <path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z" />
    <path d="M18.5 16.5l.8 2 2 .8-2 .8-.8 2-.8-2-2-.8 2-.8z" />
  </svg>
)

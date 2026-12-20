import type { ReactNode } from 'react'

interface Props {
  icon: ReactNode
  title: string
  desc: string
  children?: ReactNode
}

/** 全站统一引导空态：大渐变图标 + 标题 + 说明 + 快捷操作区 */
export default function EmptyHero({ icon, title, desc, children }: Props) {
  return (
    <div className="empty-hero">
      <div className="empty-hero-icon">{icon}</div>
      <div className="empty-hero-title">{title}</div>
      <div className="empty-hero-desc">{desc}</div>
      {children ? <div className="empty-hero-actions">{children}</div> : null}
    </div>
  )
}
import { memo, type ReactNode } from 'react'

// 退场期间冻结内容快照，防止业务状态先清空导致关闭瞬间闪烁。
export const ExitFrame = memo(
  ({ children }: { children: ReactNode; exiting: boolean }) => <>{children}</>,
  (_, next) => next.exiting,
)

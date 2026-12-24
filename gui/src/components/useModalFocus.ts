import { useLayoutEffect, useRef } from 'react'

export function useModalFocus(open: boolean) {
  const dialog = useRef<HTMLDialogElement>(null)
  const initialFocus = useRef<HTMLButtonElement>(null)
  useLayoutEffect(() => {
    const element = dialog.current
    if (!open || !element) return
    const trigger = document.activeElement
    element.showModal()
    initialFocus.current?.focus()
    return () => {
      element.close()
      if (trigger instanceof HTMLElement && trigger.isConnected) trigger.focus()
    }
  }, [open])
  return { dialog, initialFocus }
}

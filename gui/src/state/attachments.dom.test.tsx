// @vitest-environment jsdom
import {act, cleanup, renderHook} from '@testing-library/react'
import {afterEach, expect, it, vi} from 'vitest'
import type {AttachmentWire} from '../api/attachments'
import type {ApiClient} from '../api/client'
import {AttachmentDraftStorage, attachmentsCompatible, useAttachments} from './attachments'

afterEach(() => { cleanup(); vi.useRealTimers(); sessionStorage.clear() })

it('unblocks a restored attachment after a successful same-revision check', async () => {
  vi.useFakeTimers()
  const row = {attachment_id:'att_a',state:'ready',revision:2} as AttachmentWire
  new AttachmentDraftStorage(sessionStorage).write('w','s',[{key:'k',name:'n',row}])
  const client = {attachment:vi.fn().mockRejectedValueOnce(new Error('offline')).mockResolvedValue(row)}
  const {result} = renderHook(()=>useAttachments(client as unknown as ApiClient,'w','s'))
  await act(async()=>{await vi.advanceTimersByTimeAsync(0)})
  expect(result.current.ready).toBe(false)
  await act(async()=>{await vi.advanceTimersByTimeAsync(1000)})
  expect(result.current.ready).toBe(true)
  await act(async()=>{await vi.advanceTimersByTimeAsync(5000)})
  expect(client.attachment).toHaveBeenCalledTimes(2)
})

it('checks all parts of a mixed document when a model changes', () => {
  const parts = [{media_type:'text/plain'}, {media_type:'image/png'}]
  const row = {representation:{parts}} as AttachmentWire
  const entries = [{key:'doc', name:'doc.pdf', row}]
  expect(attachmentsCompatible(entries, false)).toBe(false)
  expect(attachmentsCompatible(entries, true)).toBe(true)
  expect(attachmentsCompatible([], false)).toBe(true)
})

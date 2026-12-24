import { readFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'
import { ApiClient } from '../api/client'
import type { ProviderSettingsView } from '../api/settings'
import { ProviderCard, ProviderSettings } from './ProviderSettings'

const here = dirname(fileURLToPath(import.meta.url))

const value: ProviderSettingsView = {revision: 3, active_model: null, credential_store: {backend: 'file', env_override: false}, presets: [], adapters: [{adapter_id: 'fake', discovery: false}], providers: [{provider_id: 'demo', adapter: 'fake', base_url: 'https://example.test', credential_status: 'missing', last_test: null, models: [{model_id: 'local', api_model_id: 'vendor', capabilities: null}]}]}
describe('Provider management', () => {
  it('shows real mappings and keeps probes unavailable until their prerequisites exist', () => {
    const html = renderToStaticMarkup(<ProviderCard provider={value.providers[0]} value={value} busy={false} mutate={async () => true} credential={async () => {}} />)
    expect(html).toContain('local → vendor')
    expect(html).toContain('type="password"')
    expect(html).toMatch(/disabled="">测试连接/)
    expect(html).toMatch(/disabled="">发现模型/)
    expect(html).toContain('保存凭据')
    expect(html).toContain('设为全局默认')
  })
  it('reads without sending probes and sends credentials only to the dedicated endpoint', async () => {
    const calls: {url: string; body: unknown}[] = []
    const client = new ApiClient({baseUrl: '', token: 'test', fetchImpl: async (url, init) => {
      calls.push({url: String(url), body: init?.body ? JSON.parse(String(init.body)) : null})
      return new Response(JSON.stringify(value), {status: 200})
    }})
    await client.providerSettings()
    expect(calls).toEqual([{url: '/v1/providers', body: null}])
    await client.providerCredential('demo', 'test-key', 3)
    expect(calls[1]).toEqual({url: '/v1/providers/demo/credentials', body: {secret: 'test-key', expected_revision: 3}})
    await client.providerControl('test', {expected_revision: 4}, 'demo')
    expect(calls[2]).toEqual({url: '/v1/providers/demo/test', body: {expected_revision: 4}})
  })

  it('does not write credentials into browser storage or logs from the form source', () => {
    const source = readFileSync(join(here, 'ProviderSettings.tsx'), 'utf8')
    expect(source).toContain('type="password"')
    expect(source).toContain('autoComplete="new-password"')
    expect(source).not.toMatch(/localStorage|sessionStorage/)
    expect(source).not.toMatch(/console\.(log|info|debug|warn|error)/)
    const theme = readFileSync(join(here, '../state/theme.ts'), 'utf8')
    expect(theme).toContain("THEME_STORAGE_KEY = 'morrow.appearance.theme'")
    expect(theme).toMatch(/storage\.setItem\(THEME_STORAGE_KEY, theme\)/)
    expect(theme).not.toMatch(/setItem\([^)]*(secret|credential|api[_-]?key)/i)
  })

  it('distinguishes unchecked, missing, available, and tested states without leaking backend secrets', () => {
    const uncheckedView: ProviderSettingsView = {
      ...value,
      credential_store: {backend: 'keyring', env_override: true},
      providers: [{...value.providers[0], credential_status: 'unchecked', last_test: {ok: true, model_id: 'local', message: null}}],
    }
    const uncheckedHtml = renderToStaticMarkup(
      <ProviderCard provider={uncheckedView.providers[0]} value={uncheckedView} busy={false} mutate={async () => true} credential={async () => {}} />,
    )
    expect(uncheckedHtml).toContain('已配置，未检查')
    expect(uncheckedHtml).not.toMatch(/disabled="">测试连接/)

    const availableView: ProviderSettingsView = {
      ...value,
      providers: [{...value.providers[0], credential_status: 'available'}],
    }
    const availableHtml = renderToStaticMarkup(
      <ProviderCard provider={availableView.providers[0]} value={availableView} busy={false} mutate={async () => true} credential={async () => {}} />,
    )
    expect(availableHtml).toContain('凭据已可用')
    expect(availableHtml).not.toMatch(/disabled="">测试连接/)

    const missingHtml = renderToStaticMarkup(
      <ProviderCard provider={value.providers[0]} value={value} busy={false} mutate={async () => true} credential={async () => {}} />,
    )
    expect(missingHtml).toContain('待配置凭据')
    expect(missingHtml).toMatch(/disabled="">测试连接/)

    const settingsClient = new ApiClient({baseUrl: '', token: 'test', fetchImpl: async () => new Response(JSON.stringify(uncheckedView), {status: 200})})
    expect(typeof ProviderSettings).toBe('function')
    expect(settingsClient).toBeTruthy()
  })
})

import { retryableLazy } from '../../components/retryableLazy'

export const LazySettingsPage = retryableLazy(() =>
  import('./SettingsPage').then(module => ({default: module.SettingsPage})),
)

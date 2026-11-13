import { request } from './client'
import type { StorageVolume } from '../types'

export const storageApi = {
  volumes() { return request<{ items: StorageVolume[] }>('/admin/storage/volumes') },
  create(data: { volume_id: string; root: string; label: string }) { return request<StorageVolume>('/admin/storage/volumes', {method:'POST', body: JSON.stringify(data)}) },
}

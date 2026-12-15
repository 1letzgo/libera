<template>
  <div class="min-w-0 flex-1 overflow-y-auto">
    <div class="flex max-w-[1180px] flex-col gap-[18px] px-4 pt-5 pb-12 md:px-9 md:pt-7">
      <header class="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 class="page-title">Settings</h1>
          <p class="mt-1 text-sm text-ink-soft">How books are downloaded and named.</p>
        </div>
        <div class="flex items-center gap-3">
          <span v-if="saved" class="text-sm font-medium text-ok-ink" role="status">Saved</span>
          <span v-else-if="saveError" class="text-sm text-destructive" role="alert">{{ saveError }}</span>
          <button type="button" class="btn-primary" :disabled="!settings || saving" @click="save">
            {{ saving ? 'Saving…' : 'Save settings' }}
          </button>
        </div>
      </header>

      <template v-if="settings">
        <div class="grid items-start gap-[18px] lg:grid-cols-2">
        <section class="card flex flex-col gap-5 p-5 md:p-6" aria-labelledby="s-downloads">
          <h2 id="s-downloads" class="text-base font-semibold">Downloads</h2>
          <label class="flex flex-col gap-1.5 text-sm font-medium">
            Default format
            <SelectField v-model="settings.default_format" :options="formatOptions" />
            <span class="text-xs font-normal text-ink-soft">Each book's panel can override this.</span>
          </label>
          <label class="flex flex-col gap-1.5 text-sm font-medium">
            Downloads at the same time
            <SelectField v-model="downloadWorkers" :options="workerOptions" />
            <span class="text-xs font-normal text-ink-soft">Takes effect after the app restarts. Fewer is gentler on Audible's limits.</span>
          </label>
        </section>

        <section class="card flex flex-col gap-4 p-5 md:p-6" aria-labelledby="s-tools">
          <h2 id="s-tools" class="text-base font-semibold">Library tools</h2>
          <div class="flex flex-col gap-2">
            <span class="text-sm font-medium">Find downloaded files</span>
            <span class="text-xs text-ink-soft">Looks in the output folder for books' audio files, e.g. after copying books in, and finds downloaded books whose files were moved.</span>
            <div class="flex flex-wrap items-center gap-3">
              <button type="button" class="btn-secondary" :disabled="rescanning" @click="rescan">
                <SearchIcon class="size-4" />{{ rescanning ? 'Looking…' : 'Find files' }}
              </button>
              <span v-if="rescanMessage" class="text-sm text-ink-soft" role="status">{{ rescanMessage }}</span>
            </div>
          </div>
          <div class="flex flex-col gap-2 border-t border-line-faint pt-4">
            <span class="text-sm font-medium">Export the library</span>
            <div class="flex flex-wrap gap-2">
              <a class="btn-secondary" href="/api/library/export?format=csv" download="library.csv"><DownloadIcon class="size-4" />CSV</a>
              <a class="btn-secondary" href="/api/library/export?format=json" download="library.json"><DownloadIcon class="size-4" />JSON</a>
            </div>
          </div>
        </section>

        <section class="lg:col-span-2 card flex flex-col gap-4 p-5 md:p-6" aria-labelledby="s-abs">
          <h2 id="s-abs" class="text-base font-semibold">Audiobookshelf</h2>
          <p class="text-xs text-ink-soft">
            Connect your Audiobookshelf server to see which books it already has. Books it doesn't have are listed under
            “New” in the library. It is read every 30 minutes and when you refresh here.
          </p>
          <div class="grid gap-4 md:grid-cols-2">
            <label class="flex flex-col gap-1.5 text-sm font-medium">
              Server URL
              <Input v-model="absUrl" class="h-10 font-normal" type="url" placeholder="http://192.168.1.10:13378" autocomplete="off" />
            </label>
            <label class="flex flex-col gap-1.5 text-sm font-medium">
              API token
              <Input v-model="absToken" class="h-10 font-normal" type="password" autocomplete="off"
                :placeholder="abs?.token_set ? 'Saved (leave empty to keep it)' : 'Settings → Users → your user → API token'" />
            </label>
          </div>
          <div class="flex flex-wrap items-center gap-3">
            <button type="button" class="btn-secondary" :disabled="absBusy || !absUrl" @click="saveAbs">{{ absBusy ? 'Connecting…' : 'Save & connect' }}</button>
            <button v-if="abs?.configured" type="button" class="btn-secondary" :disabled="absBusy" @click="syncAbs"><RefreshCwIcon class="size-4" />Refresh</button>
            <button v-if="abs?.configured" type="button" class="btn-secondary" :disabled="absBusy" @click="disconnectAbs">Disconnect</button>
            <span class="text-sm" :class="abs?.error || absMessage ? 'text-destructive' : 'text-ink-soft'" role="status">{{ absLine }}</span>
          </div>
        </section>

        <section class="lg:col-span-2 card flex flex-col gap-5 p-5 md:p-6" aria-labelledby="s-layout">
          <h2 id="s-layout" class="text-base font-semibold">Library structure</h2>
          <LayoutCurrent :layout="settings.naming" @change="settingsStore.openLayoutDialog()" />
        </section>

        <section class="lg:col-span-2 card flex flex-col gap-1.5 p-5 md:p-6" aria-labelledby="s-about">
          <h2 id="s-about" class="text-base font-semibold">About</h2>
          <p class="text-sm text-ink-soft">Libera: a self-hosted manager for your Audible library.</p>
        </section>
        </div>
      </template>
      <p v-else-if="loadError" class="rounded-xl bg-warn-soft p-4 text-sm text-warn-deep">Couldn't load settings: {{ loadError }}</p>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, watch } from 'vue'
import { DownloadIcon, RefreshCwIcon, SearchIcon } from '@lucide/vue'
import type { AbsStatus, Settings } from '@/api/client'
import { api } from '@/api/client'
import { Input } from '@/components/ui/input'
import LayoutCurrent from '@/components/shared/LayoutCurrent.vue'
import { SelectField, type SelectOption } from '@/components/ui/select'
import { useSettingsStore } from '@/stores/settings'

const formatOptions: SelectOption<Settings['default_format']>[] = [
  { value: 'm4b', label: 'M4B (recommended: original audio, no re-encode)' },
  { value: 'mp3', label: 'MP3 (re-encoded with LAME)' },
]

// 1 to 5 at once: more than that mostly gets Audible to throttle the account.
const workerOptions: SelectOption[] = [
  { value: '1', label: '1 (gentlest)' },
  { value: '2', label: '2' },
  { value: '3', label: '3 (recommended)' },
  { value: '4', label: '4' },
  { value: '5', label: '5' },
]

const settings = ref<Settings | null>(null)
// The dropdown works in strings; the setting is a number.
const downloadWorkers = computed({
  get: () => String(settings.value?.download_workers ?? 3),
  set: (value: string) => {
    if (settings.value) settings.value.download_workers = Number(value)
  },
})
const settingsStore = useSettingsStore()

const saved = ref(false)
const saving = ref(false)
const saveError = ref('')
const loadError = ref('')

// The dialog can change the layout while this page is open.
watch(
  () => settingsStore.naming,
  (naming) => {
    if (settings.value) settings.value.naming = naming
  },
)

onMounted(async () => {
  try {
    settings.value = await api.settings.get()
    abs.value = await api.audiobookshelf.status()
    absUrl.value = abs.value.url
  } catch (e) {
    loadError.value = e instanceof Error ? e.message : String(e)
  }
})

async function save() {
  if (!settings.value) return
  saving.value = true
  saveError.value = ''
  try {
    const { download_workers, default_format } = settings.value // the layout is changed in its own dialog
    await api.settings.update({ download_workers, default_format })
    await settingsStore.load() // the book panel's "Default — M4B" follows this
    saved.value = true
    setTimeout(() => (saved.value = false), 2500)
  } catch (e) {
    saveError.value = `Couldn't save: ${e instanceof Error ? e.message : e}`
  } finally {
    saving.value = false
  }
}

function rescanSummary(matched: number, relinked: number) {
  const books = (n: number) => `book${n === 1 ? '' : 's'}`
  const found = matched ? `Found ${matched} more downloaded ${books(matched)}.` : ''
  const moved = relinked ? `Found where ${relinked} ${books(relinked)} had moved.` : ''
  return [found, moved].filter(Boolean).join(' ') || 'No new files found.'
}

const rescanning = ref(false)
const rescanMessage = ref('')
async function rescan() {
  rescanning.value = true
  rescanMessage.value = ''
  try {
    const { matched, relinked } = await api.library.rescan()
    rescanMessage.value = rescanSummary(matched, relinked)
  } catch (e) {
    rescanMessage.value = `Failed: ${e instanceof Error ? e.message : e}`
  } finally {
    rescanning.value = false
  }
}

// --- Audiobookshelf ---------------------------------------------------------------------
const abs = ref<AbsStatus | null>(null)
const absUrl = ref('')
const absToken = ref('') // never loaded: the server keeps it
const absBusy = ref(false)
const absMessage = ref('')

const absLine = computed(() => {
  if (absMessage.value) return absMessage.value
  const a = abs.value
  if (!a?.configured) return 'Not connected'
  if (a.error) return a.error
  if (!a.synced_at) return 'Not read yet'
  return `${a.item_count} item${a.item_count === 1 ? '' : 's'} · read ${new Date(a.synced_at).toLocaleString()}`
})

async function absCall(fn: () => Promise<AbsStatus>) {
  absBusy.value = true
  absMessage.value = ''
  try {
    abs.value = await fn()
    absToken.value = ''
  } catch (e) {
    absMessage.value = `Failed: ${e instanceof Error ? e.message : e}`
  } finally {
    absBusy.value = false
  }
}

const saveAbs = () => absCall(() => api.audiobookshelf.configure({ url: absUrl.value, token: absToken.value || undefined }))
const syncAbs = () => absCall(() => api.audiobookshelf.sync())
async function disconnectAbs() {
  await absCall(() => api.audiobookshelf.configure({ url: '', token: '' }))
  absUrl.value = ''
}
</script>

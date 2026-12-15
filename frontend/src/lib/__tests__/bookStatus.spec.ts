import { describe, expect, it } from 'vitest'
import { bookStatus } from '../bookStatus'

describe('bookStatus', () => {
  it('marks non-downloadable books as unavailable even after a prior error', () => {
    const status = bookStatus({ download_status: 'error', last_format: null, is_downloadable: false })
    expect(status.state).toBe('unavailable')
    expect(status.label).toBe('Not downloadable')
  })

  it('keeps already-downloaded books as downloaded even if no longer downloadable', () => {
    const status = bookStatus({ download_status: 'downloaded', last_format: 'm4b', is_downloadable: false })
    expect(status.state).toBe('downloaded')
    expect(status.label).toBe('Downloaded · M4B')
  })

  it('marks downloadable books as none by default', () => {
    const status = bookStatus({ download_status: 'not_downloaded', last_format: null, is_downloadable: true })
    expect(status.state).toBe('none')
  })

  it('marks books on the Audiobookshelf server (by ASIN) as in library, the end state', () => {
    expect(bookStatus({ download_status: 'downloaded', last_format: 'm4b', in_abs: true }).state).toBe('in_library')
    expect(bookStatus({ download_status: 'not_downloaded', last_format: null, in_abs: true }).label).toBe('In library')
    expect(bookStatus({ download_status: 'downloaded', last_format: 'm4b', in_abs: false }).state).toBe('downloaded')
    expect(bookStatus({ download_status: 'not_downloaded', last_format: null, in_abs: null }).state).toBe('none')
  })

  it('starts the sequence New -> Downloaded -> In library', () => {
    expect(bookStatus({ download_status: 'not_downloaded', last_format: null, in_abs: false }).label).toBe('New')
    expect(bookStatus({ download_status: 'not_downloaded', last_format: null, in_abs: null }).label).toBe('New')
  })
})

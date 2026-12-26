import { useEffect, useState } from "react"
import {
  addUserProfileEntry,
  deleteUserProfileEntry,
  getUserProfile,
  updateUserProfileEntry,
  type UserProfileEntry,
} from "../services/api"

function UserProfileManager() {
  const [entries, setEntries] = useState<UserProfileEntry[]>([])
  const [loading, setLoading] = useState(true)
  const [saving, setSaving] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [category, setCategory] = useState("")
  const [value, setValue] = useState("")
  const [edits, setEdits] = useState<Record<string, string>>({})

  useEffect(() => {
    let active = true
    getUserProfile()
      .then(({ entries: loaded }) => {
        if (active) setEntries(loaded)
      })
      .catch((cause: unknown) => {
        if (active) setError(cause instanceof Error ? cause.message : "Could not load user profile.")
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [])

  const addEntry = async () => {
    if (!category.trim() || !value.trim()) return
    setSaving(true)
    setError(null)
    try {
      const created = await addUserProfileEntry({
        category: category.trim(),
        key: category.trim(),
        value: value.trim(),
      })
      setEntries((current) => [...current.filter((item) => item.id !== created.id), created])
      setCategory("")
      setValue("")
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not save profile entry.")
    } finally {
      setSaving(false)
    }
  }

  const saveEntry = async (entry: UserProfileEntry) => {
    const updatedValue = edits[entry.id]?.trim()
    if (!updatedValue) return
    setSaving(true)
    setError(null)
    try {
      const updated = await updateUserProfileEntry(entry.id, updatedValue)
      setEntries((current) => current.map((item) => item.id === entry.id ? updated : item))
      setEdits((current) => {
        const next = { ...current }
        delete next[entry.id]
        return next
      })
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not update profile entry.")
    } finally {
      setSaving(false)
    }
  }

  const removeEntry = async (entry: UserProfileEntry) => {
    setSaving(true)
    setError(null)
    try {
      await deleteUserProfileEntry(entry.id)
      setEntries((current) => current.filter((item) => item.id !== entry.id))
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Could not remove profile entry.")
    } finally {
      setSaving(false)
    }
  }

  return (
    <section className="rounded-2xl border border-white/10 bg-[#11182B] p-6">
      <h3 className="text-lg font-semibold">Assistant memory profile</h3>
      <p className="mt-1 text-sm text-gray-500">
        Review and correct stable preferences used to personalize future replies.
      </p>

      {error && <p role="alert" className="mt-4 text-sm text-rose-300">{error}</p>}
      {loading ? (
        <p className="mt-5 text-sm text-gray-400">Loading profile...</p>
      ) : entries.length ? (
        <div className="mt-5 space-y-3">
          {entries.map((entry) => (
            <div key={entry.id} className="rounded-xl border border-[#263449] bg-[#0F172A] p-4">
              <div className="flex flex-wrap items-start justify-between gap-3">
                <div className="min-w-0 flex-1">
                  <p className="text-xs uppercase tracking-wide text-sky-300">{entry.category}</p>
                  <textarea
                    aria-label={`Profile value for ${entry.category}`}
                    value={edits[entry.id] ?? entry.value}
                    onChange={(event) =>
                      setEdits((current) => ({ ...current, [entry.id]: event.target.value }))
                    }
                    rows={2}
                    className="mt-2 w-full resize-y rounded-lg border border-[#263449] bg-[#111827] px-3 py-2 text-sm text-slate-50 outline-none focus:border-sky-400"
                  />
                  <p className="mt-2 text-xs text-gray-500">Source: {entry.evidence}</p>
                </div>
                <div className="flex gap-2">
                  {edits[entry.id] !== undefined && (
                    <button
                      type="button"
                      disabled={saving}
                      onClick={() => void saveEntry(entry)}
                      className="rounded-lg bg-[#2563EB] px-3 py-2 text-xs font-medium disabled:opacity-50"
                    >
                      Save
                    </button>
                  )}
                  <button
                    type="button"
                    disabled={saving}
                    onClick={() => void removeEntry(entry)}
                    className="rounded-lg border border-white/10 px-3 py-2 text-xs text-gray-300 hover:bg-white/5 disabled:opacity-50"
                  >
                    Remove
                  </button>
                </div>
              </div>
            </div>
          ))}
        </div>
      ) : (
        <p className="mt-5 text-sm text-gray-400">No long-term preferences have been saved.</p>
      )}

      <div className="mt-5 grid gap-3 sm:grid-cols-[minmax(0,0.4fr)_minmax(0,1fr)_auto]">
        <input
          aria-label="Profile category"
          value={category}
          onChange={(event) => setCategory(event.target.value)}
          placeholder="Category (e.g. learning)"
          className="rounded-lg border border-[#263449] bg-[#0F172A] px-3 py-2 text-sm outline-none focus:border-sky-400"
        />
        <input
          aria-label="Profile preference"
          value={value}
          onChange={(event) => setValue(event.target.value)}
          placeholder="Stable preference or constraint"
          className="rounded-lg border border-[#263449] bg-[#0F172A] px-3 py-2 text-sm outline-none focus:border-sky-400"
        />
        <button
          type="button"
          disabled={saving || !category.trim() || !value.trim()}
          onClick={() => void addEntry()}
          className="rounded-lg bg-[#2563EB] px-4 py-2 text-sm font-medium disabled:opacity-50"
        >
          Add
        </button>
      </div>
    </section>
  )
}

export default UserProfileManager

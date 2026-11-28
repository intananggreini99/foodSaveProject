'use client'

import { useEffect, useRef, useState } from 'react'
import { createReport, getEmailDraft, getEmailHistory, getEmailSender, retryEmail, type EmailSender } from '@/lib/api'
import { errorText } from './context'
import { EmailSenderForm, SenderBadge } from './EmailSender'
import { Field, Icon, selectClass } from './ui'

const EMAIL = /^[^\s@]+@[^\s@]+\.[^\s@]+$/
const wait = (ms: number) => new Promise((resolve) => setTimeout(resolve, ms))

type Props = {
  startsOn: string
  endsOn: string
  periodType: 'weekly' | 'monthly' | 'custom'
  category: string | null
  filterText: string
  onClose: () => void
  onDone: (title: string, body: string) => void
}

/**
 * Kirim laporan lewat email: pengirim = email login (SMTP AUTH), penerima diketik user,
 * subjek dan pesan singkat terisi otomatis dari ringkasan laporan dan tetap bisa diedit.
 */
export default function SendReportEmail({ startsOn, endsOn, periodType, category, filterText, onClose, onDone }: Props) {
  const [sender, setSender] = useState<EmailSender | null>(null)
  const [setupOpen, setSetupOpen] = useState(false)
  const [recipient, setRecipient] = useState('')
  const [subject, setSubject] = useState('')
  const [message, setMessage] = useState('')
  const [format, setFormat] = useState<'pdf' | 'xlsx'>('pdf')
  const [draftLoading, setDraftLoading] = useState(true)
  const [problem, setProblem] = useState<string | null>(null)
  const [status, setStatus] = useState<{ phase: 'edit' | 'sending' | 'failed'; text: string; reportId?: string }>({ phase: 'edit', text: '' })
  const lastDraft = useRef({ subject: '', message: '' })
  const alive = useRef(true)

  useEffect(() => () => { alive.current = false }, [])

  useEffect(() => {
    getEmailSender().then((value) => { setSender(value); setSetupOpen(!value.verified) }).catch((reason) => setProblem(errorText(reason)))
  }, [])

  async function loadDraft(fileFormat: 'pdf' | 'xlsx', force: boolean) {
    setDraftLoading(true)
    try {
      const draft = await getEmailDraft({ starts_on: startsOn, ends_on: endsOn, waste_category: category, file_format: fileFormat })
      // Pesan yang sudah diedit user tidak ditimpa, kecuali user meminta isi ulang.
      setSubject((current) => (force || !current || current === lastDraft.current.subject ? draft.subject : current))
      setMessage((current) => (force || !current || current === lastDraft.current.message ? draft.message : current))
      lastDraft.current = { subject: draft.subject, message: draft.message }
    } catch (reason) {
      setProblem(errorText(reason))
    } finally {
      setDraftLoading(false)
    }
  }

  useEffect(() => { void loadDraft('pdf', true) }, []) // eslint-disable-line react-hooks/exhaustive-deps

  function changeFormat(value: 'pdf' | 'xlsx') {
    setFormat(value)
    // Pesan yang sudah diedit tetap dipakai; hanya nama jenis lampirannya yang disesuaikan.
    setMessage((current) => current.replace(/file (PDF|Excel) terlampir/, `file ${value === 'pdf' ? 'PDF' : 'Excel'} terlampir`))
    void loadDraft(value, false)
  }

  async function follow(reportId: string, to: string) {
    for (let i = 0; i < 30 && alive.current; i += 1) {
      await wait(i === 0 ? 800 : 1500)
      let history
      try { history = await getEmailHistory(reportId) } catch { continue }
      const delivery = history.delivery
      if (!delivery) continue
      if (delivery.status === 'sent') {
        onDone('Email terkirim', `Laporan dikirim dari ${delivery.sender_email ?? sender?.sender_email} ke ${to} lewat SMTP ${sender?.host ?? ''}.\nFilter: ${filterText}.`)
        return
      }
      if (delivery.status === 'failed') {
        setStatus({ phase: 'failed', text: delivery.last_error ?? 'Pengiriman gagal.', reportId })
        return
      }
      setStatus({ phase: 'sending', reportId, text: delivery.attempts && delivery.last_error
        ? `Percobaan ${delivery.attempts} gagal: ${delivery.last_error} Pekerja laporan akan mencoba lagi otomatis.`
        : `Mengirim dari ${sender?.sender_email} ke ${to}...` })
    }
    if (alive.current) onDone('Email masih dalam antrean', `Laporan untuk ${to} belum terkirim setelah 45 detik. Pastikan layanan report-worker berjalan (docker compose ps report-worker); status terakhir bisa dilihat lagi nanti.`)
  }

  async function send() {
    const to = recipient.trim()
    if (!EMAIL.test(to)) { setProblem('Isi alamat email penerima yang valid, mis. pemilik@restoran.com.'); return }
    if (!subject.trim() || !message.trim()) { setProblem('Subjek dan pesan tidak boleh kosong.'); return }
    setProblem(null)
    setStatus({ phase: 'sending', text: 'Membuat file laporan...' })
    try {
      const report = await createReport({
        starts_on: startsOn, ends_on: endsOn, period_type: periodType, waste_category: category, search: null,
        sort_order: 'date_asc', file_format: format, email_recipient: to, email_subject: subject.trim(), email_message: message.trim(),
      })
      if (report.generation_status !== 'ready') {
        setStatus({ phase: 'edit', text: '' })
        setProblem('Backend gagal membuat file laporan. Periksa log layanan api lalu coba lagi.')
        return
      }
      setStatus({ phase: 'sending', reportId: report.id, text: `Mengirim dari ${sender?.sender_email} ke ${to}...` })
      await follow(report.id, to)
    } catch (reason) {
      setStatus({ phase: 'edit', text: '' })
      setProblem(errorText(reason))
      getEmailSender().then((value) => { setSender(value); if (!value.verified) setSetupOpen(true) }).catch(() => undefined)
    }
  }

  async function resend() {
    if (!status.reportId) return
    const reportId = status.reportId
    setStatus({ phase: 'sending', reportId, text: 'Mengirim ulang...' })
    try {
      await retryEmail(reportId)
      await follow(reportId, recipient.trim())
    } catch (reason) {
      setStatus({ phase: 'failed', reportId, text: errorText(reason) })
    }
  }

  const ready = Boolean(sender?.verified && sender.mail_enabled)
  const sending = status.phase === 'sending'

  return <div className="fixed inset-0 z-[80] grid place-items-center bg-slate-950/40 p-4" onMouseDown={() => !sending && onClose()}>
    <article onMouseDown={(e) => e.stopPropagation()} className="max-h-[92vh] w-full max-w-lg overflow-y-auto rounded-2xl bg-white p-6 shadow-2xl">
      <div className="flex justify-between"><div><p className="text-xs font-semibold text-emerald-700">SIAPKAN LAPORAN</p><h3 className="mt-1 text-xl font-bold">Kirim ke Email</h3></div><button disabled={sending} onClick={onClose}><Icon name="close"/></button></div>
      <div className="mt-6 space-y-4">
        <SenderBadge sender={sender}/>
        {sender && (setupOpen || !ready) ? <div className="rounded-xl border border-slate-200 p-4"><div className="mb-3 flex items-center justify-between"><p className="text-xs font-bold">Hubungkan email pengirim</p>{ready && <button onClick={() => setSetupOpen(false)} className="text-[11px] font-semibold text-slate-500">Tutup</button>}</div><EmailSenderForm sender={sender} onChange={(value) => { setSender(value); if (value.verified) setSetupOpen(false) }}/></div>
          : sender && <button onClick={() => setSetupOpen(true)} className="text-[11px] font-semibold text-emerald-700">Ubah pengaturan email pengirim</button>}
        <Field label="Penerima email" type="email" value={recipient} onChange={setRecipient} placeholder="Ketik alamat penerima, mis. pemilik@restoran.com"/>
        <Field label="Subjek" value={subject} onChange={setSubject} placeholder={draftLoading ? 'Menyiapkan subjek...' : ''}/>
        <label className="block"><span className="mb-2 flex items-center justify-between text-xs font-semibold"><span>Pesan singkat (otomatis, bisa diedit)</span><button type="button" disabled={draftLoading} onClick={() => void loadDraft(format, true)} className="font-semibold text-emerald-700 disabled:opacity-50">Isi ulang otomatis</button></span><textarea value={message} onChange={(e) => setMessage(e.target.value)} placeholder={draftLoading ? 'Menyusun ringkasan laporan...' : ''} className="min-h-52 w-full rounded-xl border border-slate-200 p-3 text-sm leading-6"/></label>
        <label className="block"><span className="mb-2 block text-xs font-semibold">Lampiran</span><select value={format} onChange={(e) => changeFormat(e.target.value as 'pdf' | 'xlsx')} className={selectClass}><option value="pdf">PDF</option><option value="xlsx">Excel (.xlsx)</option></select></label>
        <p className="text-xs text-slate-400">Filter laporan: {filterText}.</p>
      </div>
      {problem && <p className="mt-4 rounded-xl border border-red-200 bg-red-50 p-3 text-xs leading-5 text-red-700">{problem}</p>}
      {status.phase !== 'edit' && <div className={`mt-4 rounded-xl border p-3 text-xs leading-5 ${status.phase === 'failed' ? 'border-red-200 bg-red-50 text-red-700' : 'border-emerald-200 bg-emerald-50 text-emerald-800'}`}>{status.phase === 'failed' ? <><strong>Email gagal dikirim.</strong> {status.text}</> : status.text}</div>}
      {status.phase === 'failed'
        ? <div className="mt-4 flex gap-2"><button onClick={() => void resend()} className="flex-1 rounded-xl bg-[#173d32] py-3 text-sm font-bold text-white">Kirim Ulang</button><button onClick={() => setSetupOpen(true)} className="rounded-xl border border-slate-200 px-4 text-xs font-semibold">Periksa pengirim</button></div>
        : <button disabled={sending || !ready || draftLoading} onClick={() => void send()} className="mt-6 w-full rounded-xl bg-[#173d32] py-3 text-sm font-bold text-white disabled:opacity-60">{sending ? 'Mengirim...' : ready ? 'Kirim Email' : 'Hubungkan email pengirim dulu'}</button>}
    </article>
  </div>
}

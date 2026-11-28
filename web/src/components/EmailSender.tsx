'use client'

import { useState } from 'react'
import { deleteEmailSender, saveEmailSender, testEmailSender, type EmailSender, type SmtpSecurity } from '@/lib/api'
import { errorText } from './context'
import { Field, Icon, selectClass } from './ui'

const GMAIL = { host: 'smtp.gmail.com', port: 587, security: 'starttls' as SmtpSecurity }

export function senderStatus(sender: EmailSender | null) {
  if (!sender) return { tone: 'slate', text: 'Memeriksa email pengirim...' }
  if (!sender.mail_enabled) return { tone: 'amber', text: 'Pengiriman email dimatikan di backend (MAIL_BACKEND=disabled).' }
  if (sender.verified) return { tone: 'green', text: `Terhubung lewat ${sender.host}:${sender.port}` }
  if (sender.configured) return { tone: 'red', text: sender.last_error ?? 'Login SMTP belum berhasil.' }
  return { tone: 'amber', text: 'Belum terhubung. Hubungkan email login Anda untuk mengirim laporan.' }
}

const toneClass: Record<string, string> = {
  green: 'border-emerald-200 bg-emerald-50 text-emerald-800',
  red: 'border-red-200 bg-red-50 text-red-700',
  amber: 'border-amber-200 bg-amber-50 text-amber-800',
  slate: 'border-slate-200 bg-slate-50 text-slate-500',
}

/** Status singkat pengirim: nama + email login + keadaan koneksi SMTP AUTH. */
export function SenderBadge({ sender }: { sender: EmailSender | null }) {
  const status = senderStatus(sender)
  return <div className={`rounded-xl border p-3 text-xs leading-5 ${toneClass[status.tone]}`}>
    <div className="flex items-start gap-2"><Icon name={status.tone === 'green' ? 'check' : 'alert'} size={15} className="mt-0.5 shrink-0"/><div className="min-w-0"><p className="font-semibold text-slate-700">Dari: {sender ? `${sender.sender_name} <${sender.sender_email}>` : '...'}</p><p className="break-words">{status.text}</p></div></div>
  </div>
}

/**
 * Hubungkan email login user ke SMTP AUTH. Bawaan Gmail: smtp.gmail.com:587 STARTTLS dengan
 * sandi aplikasi Google. "Server lain" untuk penyedia lain atau Mailpit (uji lokal).
 */
export function EmailSenderForm({ sender, onChange }: { sender: EmailSender | null; onChange: (sender: EmailSender) => void }) {
  const custom = Boolean(sender?.host && sender.host !== GMAIL.host)
  const [mode, setMode] = useState<'gmail' | 'other'>(custom ? 'other' : 'gmail')
  const [host, setHost] = useState(custom ? sender?.host ?? '' : 'mailpit')
  const [port, setPort] = useState(String(custom ? sender?.port ?? 1025 : 1025))
  const [security, setSecurity] = useState<SmtpSecurity>(custom ? sender?.security ?? 'none' : 'none')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  if (!sender) return null
  const email = sender.sender_email
  const googleDomain = /@(gmail|googlemail)\.com$/i.test(email)

  async function run(label: string, action: () => Promise<EmailSender | void>) {
    setBusy(label)
    setError(null)
    try {
      const result = await action()
      if (result) {
        // Hasil uji (berhasil/gagal) tampil di kartu status di atas form.
        onChange(result)
        if (result.verified) setPassword('')
      }
    } catch (reason) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  function save() {
    if (!sender?.configured && !password.trim()) { setError('Isi sandi aplikasi email lebih dulu.'); return }
    const target = mode === 'gmail' ? GMAIL : { host: host.trim(), port: Number(port), security }
    void run('Menghubungkan...', () => saveEmailSender({ ...target, password: password.trim() || null }))
  }

  async function remove() {
    await run('Menghapus...', async () => { await deleteEmailSender() })
    onChange({ ...sender!, configured: false, verified: false, host: undefined, port: undefined, last_error: null })
  }

  return <div className="space-y-3">
    <div className="inline-flex rounded-xl bg-slate-200/60 p-1">{([['gmail', 'Gmail'], ['other', 'Server lain / uji lokal']] as const).map(([value, label]) => <button type="button" key={value} onClick={() => { setMode(value); setError(null) }} className={`rounded-lg px-3 py-1.5 text-[11px] font-semibold ${mode === value ? 'bg-white text-[#173d32] shadow-sm' : 'text-slate-500'}`}>{label}</button>)}</div>
    <Field label="Email pengirim (email login, tidak bisa diubah)" value={email} readOnly/>
    {mode === 'gmail' ? <>
      {!googleDomain && <p className="rounded-xl bg-amber-50 p-3 text-[11px] leading-5 text-amber-800">Email login Anda bukan @gmail.com. Gmail hanya bisa dipakai bila alamat ini akun Google Workspace; selain itu pilih <strong>Server lain</strong>.</p>}
      <Field label={sender.has_password ? 'Sandi aplikasi Google (kosongkan bila tidak diganti)' : 'Sandi aplikasi Google (16 huruf)'} type="password" value={password} onChange={setPassword} placeholder="abcd efgh ijkl mnop"/>
      <p className="text-[11px] leading-5 text-slate-500">Bukan sandi login Gmail. Aktifkan Verifikasi 2 Langkah di akun Google, lalu buat sandi aplikasi di <a className="font-semibold text-emerald-700 underline" href="https://myaccount.google.com/apppasswords" target="_blank" rel="noreferrer">myaccount.google.com/apppasswords</a>. Dikirim lewat smtp.gmail.com:587 (STARTTLS); sandi disimpan terenkripsi.</p>
    </> : <>
      <div className="grid grid-cols-[1fr_90px] gap-3"><Field label="Server SMTP" value={host} onChange={setHost} placeholder="smtp.contoh.com"/><Field label="Port" type="number" value={port} onChange={setPort}/></div>
      <label className="block"><span className="mb-2 block text-xs font-semibold text-slate-600">Keamanan</span><select value={security} onChange={(e) => setSecurity(e.target.value as SmtpSecurity)} className={selectClass}><option value="starttls">STARTTLS (port 587)</option><option value="ssl">SSL/TLS (port 465)</option><option value="none">Tanpa enkripsi (hanya Mailpit lokal)</option></select></label>
      <Field label={sender.has_password ? 'Sandi SMTP (kosongkan bila tidak diganti)' : 'Sandi SMTP / sandi aplikasi'} type="password" value={password} onChange={setPassword}/>
      <p className="text-[11px] leading-5 text-slate-500">Username SMTP selalu email login Anda. Uji lokal tanpa Gmail: server <strong>mailpit</strong>, port <strong>1025</strong>, Tanpa enkripsi, sandi apa saja; email terlihat di http://localhost:8026.</p>
    </>}
    {error && <p className="rounded-xl border border-red-200 bg-red-50 p-3 text-[11px] leading-5 text-red-700">{error}</p>}
    <div className="flex flex-wrap gap-2"><button type="button" disabled={Boolean(busy) || !sender.mail_enabled} onClick={save} className="rounded-xl bg-[#173d32] px-4 py-2.5 text-xs font-bold text-white disabled:opacity-60">{busy === 'Menghubungkan...' ? busy : 'Simpan & Uji Koneksi'}</button>{sender.configured && <button type="button" disabled={Boolean(busy)} onClick={() => void run('Menguji...', testEmailSender)} className="rounded-xl border border-slate-200 px-4 py-2.5 text-xs font-semibold disabled:opacity-60">{busy === 'Menguji...' ? busy : 'Uji Ulang'}</button>}{sender.configured && <button type="button" disabled={Boolean(busy)} onClick={() => void remove()} className="rounded-xl px-3 py-2.5 text-xs font-semibold text-red-600 disabled:opacity-60">Hapus</button>}</div>
  </div>
}

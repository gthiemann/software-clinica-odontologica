// Gateway WhatsApp por QR -> app da clínica.
// Conecta um número (WhatsApp / WhatsApp Business) como "dispositivo vinculado" via Baileys, igual ao bot
// da manutenção, mas só cuida de CONVERSAS INDIVIDUAIS: grupos, status e canais são ignorados (o bot da
// manutenção, se estiver no mesmo número, continua com os grupos).
// Não é a API oficial da Meta: serve para teste/uso interno; para produção, prefira a Cloud API.
//
// HTTP (só na rede interna do Compose, sempre com o cabeçalho X-Gateway-Token):
//   GET  /status          -> { status, qr (data URL PNG ou null), me, erro }
//   POST /send {to,text}  -> { id }
//   POST /pair {phone}    -> { code }   (conectar por código em vez de QR)
//   POST /logout          -> desvincula o aparelho
// Mensagens recebidas vão para APP_URL/webhooks/whatsapp-qr (fila em disco se o app estiver fora).
import fs from 'node:fs'
import http from 'node:http'
import path from 'node:path'
import pino from 'pino'
import QRCode from 'qrcode'
import {
  makeWASocket, useMultiFileAuthState, DisconnectReason, fetchLatestBaileysVersion,
  Browsers, getContentType, normalizeMessageContent,
} from '@whiskeysockets/baileys'

const env = (k, d) => process.env[k] ?? d
const PORT = Number(env('GW_PORT', 3000))
const TOKEN = env('GW_TOKEN', '')
const APP_URL = env('APP_URL', 'http://app:8000')
const DADOS = env('DADOS_DIR', '/gw/dados')
const AUTH_DIR = path.join(DADOS, 'auth')
const FILA = path.join(DADOS, 'pendentes.jsonl')

const logger = pino({ level: env('LOG_LEVEL', 'warn') })
let sock = null
let estado = { status: 'iniciando', qr: null, me: null, erro: null }
let tentativas = 0

if (!TOKEN) {
  // Sem token o gateway fica parado (sem conectar), em vez de reiniciar em loop.
  console.log('WHATSAPP_GATEWAY_TOKEN vazio: gateway desligado. Defina no .env e recrie o contêiner.')
  setInterval(() => {}, 1 << 30)
} else {
  fs.mkdirSync(DADOS, { recursive: true })
  iniciar()
  servidorHttp()
}

// ------------------------------------------------------------------ envio ao app (com fila em disco)
async function postApp (corpo) {
  const r = await fetch(APP_URL + '/webhooks/whatsapp-qr', {
    method: 'POST', headers: { 'content-type': 'application/json', 'X-Gateway-Token': TOKEN },
    body: JSON.stringify(corpo), signal: AbortSignal.timeout(60000),
  })
  if (!r.ok && r.status >= 500) throw new Error(`app respondeu ${r.status}`)
}

async function entregar (m) {
  try { await postApp(m) } catch (e) {
    logger.warn({ err: e.message }, 'app indisponível; guardando na fila')
    fs.appendFileSync(FILA, JSON.stringify(m) + '\n')
  }
}

setInterval(async () => {                 // reenvia a fila a cada 30 s
  if (!TOKEN || !fs.existsSync(FILA)) return
  const linhas = fs.readFileSync(FILA, 'utf8').split('\n').filter(Boolean)
  fs.unlinkSync(FILA)
  for (const l of linhas) await entregar(JSON.parse(l))
}, 30000)

// ------------------------------------------------------------------ mensagens recebidas
const TIPOS = { conversation: 'text', extendedTextMessage: 'text', imageMessage: 'image', videoMessage: 'video',
  audioMessage: 'audio', documentMessage: 'document', stickerMessage: 'sticker', locationMessage: 'location',
  contactMessage: 'contacts', buttonsResponseMessage: 'button', templateButtonReplyMessage: 'button',
  listResponseMessage: 'interactive' }

const digitos = (jid) => (jid || '').split('@')[0].split(':')[0].replace(/\D/g, '')

async function telefoneDe (msg) {
  const jid = msg.key.remoteJid || ''
  if (jid.endsWith('@s.whatsapp.net')) return digitos(jid)
  if (jid.endsWith('@lid')) {           // WhatsApp novo: id anônimo; tenta achar o número
    const alt = msg.key.remoteJidAlt || msg.key.senderPn
    if (alt) return digitos(alt)
    try { return digitos(await sock.signalRepository.lidMapping.getPNForLID(jid)) } catch { return '' }
  }
  return ''                             // grupo, status, canal, broadcast
}

async function tratar (msg, tipoEvento) {
  const jid = msg.key?.remoteJid || ''
  if (tipoEvento !== 'notify' || !msg.message || msg.key.fromMe) return
  if (!(jid.endsWith('@s.whatsapp.net') || jid.endsWith('@lid'))) return
  const ts = Number(msg.messageTimestamp || 0)
  if (Date.now() / 1000 - ts > 24 * 3600) return
  const conteudo = normalizeMessageContent(msg.message)
  const tipoMsg = getContentType(conteudo)
  const kind = TIPOS[tipoMsg]
  if (!kind) return                     // protocolMessage, reações, edições etc.
  const corpo = conteudo[tipoMsg] || {}
  let texto = ''
  let botao = ''
  if (tipoMsg === 'conversation') texto = conteudo.conversation || ''
  else if (tipoMsg === 'extendedTextMessage') texto = corpo.text || ''
  else if (tipoMsg === 'buttonsResponseMessage') { texto = corpo.selectedDisplayText || ''; botao = corpo.selectedButtonId || '' }
  else if (tipoMsg === 'templateButtonReplyMessage') { texto = corpo.selectedDisplayText || ''; botao = corpo.selectedId || '' }
  else if (tipoMsg === 'listResponseMessage') { texto = corpo.title || ''; botao = corpo.singleSelectReply?.selectedRowId || '' }
  else texto = corpo.caption || ''
  const from = await telefoneDe(msg)
  if (!from) { logger.warn({ jid }, 'sem número para o remetente; ignorado'); return }
  await entregar({ id: msg.key.id, from, name: msg.pushName || '', text: texto, button_id: botao, kind, ts })
}

// ------------------------------------------------------------------ conexão
async function iniciar () {
  const { state, saveCreds } = await useMultiFileAuthState(AUTH_DIR)
  const { version } = await fetchLatestBaileysVersion().catch(() => ({ version: undefined }))
  sock = makeWASocket({
    version, auth: state, logger, browser: Browsers.ubuntu('Chrome'),
    markOnlineOnConnect: false, syncFullHistory: false,
    getMessage: async () => undefined,
  })
  sock.ev.on('creds.update', saveCreds)
  sock.ev.on('connection.update', async (u) => {
    if (u.qr) {
      estado = { ...estado, status: 'aguardando leitura do QR Code', qr: await QRCode.toDataURL(u.qr, { margin: 1, width: 300 }) }
    }
    if (u.connection === 'open') {
      tentativas = 0
      estado = { status: 'conectado', qr: null, me: digitos(sock.user?.id), erro: null }
      console.log('WhatsApp conectado como', estado.me)
    }
    if (u.connection === 'close') {
      const codigo = u.lastDisconnect?.error?.output?.statusCode
      if (codigo === DisconnectReason.loggedOut) {
        console.log('Aparelho desvinculado; será preciso ler o QR de novo.')
        fs.rmSync(AUTH_DIR, { recursive: true, force: true })
        estado = { status: 'desconectado (aparelho desvinculado)', qr: null, me: null, erro: null }
        setTimeout(iniciar, 2000)
      } else if (!sock.authState.creds.registered) {
        estado = { status: 'aguardando leitura do QR Code', qr: null, me: null, erro: null }
        setTimeout(iniciar, 2000)        // QR expirou sem ninguém ler: gera outro
      } else {
        tentativas++
        const espera = Math.min(60, 3 * tentativas)
        estado = { ...estado, status: `reconectando (${codigo || 'rede'})`, qr: null, erro: u.lastDisconnect?.error?.message || null }
        setTimeout(iniciar, espera * 1000)
      }
    }
  })
  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    for (const msg of messages) {
      try { await tratar(msg, type) } catch (e) { logger.error({ err: e.message }, 'erro tratando mensagem') }
    }
  })
}

// ------------------------------------------------------------------ envio (fila sequencial, 1,5 s entre mensagens)
async function jidDe (to) {
  const d = String(to || '').replace(/\D/g, '')
  if (d.length < 10) throw new Error('telefone inválido')
  const candidatos = [d]
  // Brasil: celular com e sem o nono dígito (contas antigas não têm o 9 no WhatsApp)
  if (d.startsWith('55') && d.length === 13) candidatos.push(d.slice(0, 4) + d.slice(5))
  if (d.startsWith('55') && d.length === 12 && /[6-9]/.test(d[4])) candidatos.push(d.slice(0, 4) + '9' + d.slice(4))
  for (const c of candidatos) {
    const [r] = await sock.onWhatsApp(c).catch(() => [])
    if (r?.exists) return r.jid
  }
  throw new Error('número sem WhatsApp')
}

let filaEnvio = Promise.resolve()
function enviar ({ to, text }) {
  const tarefa = filaEnvio.then(async () => {
    if (estado.status !== 'conectado') throw new Error('WhatsApp não conectado')
    if (!text) throw new Error('mensagem vazia')
    const r = await sock.sendMessage(await jidDe(to), { text: String(text).slice(0, 4000) })
    await new Promise(res => setTimeout(res, 1500))
    return r?.key?.id
  })
  filaEnvio = tarefa.catch(() => {})
  return tarefa
}

// ------------------------------------------------------------------ HTTP interno
function json (res, cod, obj) { res.writeHead(cod, { 'content-type': 'application/json' }); res.end(JSON.stringify(obj)) }

function servidorHttp () {
  http.createServer(async (req, res) => {
    if (req.headers['x-gateway-token'] !== TOKEN) return json(res, 403, { erro: 'token' })
    let corpo = ''
    for await (const c of req) corpo += c
    let dados = {}
    try { dados = corpo ? JSON.parse(corpo) : {} } catch { return json(res, 400, { erro: 'json' }) }
    try {
      if (req.method === 'GET' && req.url === '/status') return json(res, 200, estado)
      if (req.method === 'POST' && req.url === '/send') return json(res, 200, { id: await enviar(dados) })
      if (req.method === 'POST' && req.url === '/pair') {
        if (sock?.authState?.creds?.registered) return json(res, 400, { erro: 'já conectado' })
        return json(res, 200, { code: await sock.requestPairingCode(String(dados.phone || '').replace(/\D/g, '')) })
      }
      if (req.method === 'POST' && req.url === '/logout') { await sock.logout().catch(() => {}); return json(res, 200, { ok: true }) }
      json(res, 404, { erro: 'rota' })
    } catch (e) { json(res, 500, { erro: e.message }) }
  }).listen(PORT, '0.0.0.0', () => console.log(`gateway na porta ${PORT} (rede interna)`))
}

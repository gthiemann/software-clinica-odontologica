"""Integração oficial WhatsApp Business Platform (Cloud API da Meta).

Sem credenciais (WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID), o envio roda em
modo simulado: nada sai para a Meta e a mensagem é registrada como
"simulada" no sistema. Com credenciais, envia de verdade pela Graph API.

Ponto de extensão para LLM (opcional, desligado por padrão): se
WHATSAPP_LLM_ENABLED=1 e houver WHATSAPP_LLM_API_KEY, uma implementação
futura pode gerar a resposta em `llm_reply()`; hoje ela retorna None e o
fluxo determinístico de intenções em pt-BR responde sozinho. Nenhuma chave
real deve ir para o código/repositório — só no .env do servidor.
"""
import json
import os
import re
import unicodedata
import urllib.error
import urllib.request


def normalize_phone_br(value):
    """Normaliza telefone brasileiro para dígitos com DDI 55.

    '(41) 99999-0000' -> '5541999990000'; '41999990000' -> idem;
    '5541999990000' permanece. Retorna '' se não der para normalizar.
    """
    digits = re.sub(r"\D", "", value or "")
    if digits.startswith("0"):
        digits = digits.lstrip("0")
    if len(digits) in (10, 11):          # DDD + número, sem DDI
        digits = "55" + digits
    if len(digits) in (12, 13) and digits.startswith("55"):
        return digits
    return digits if len(digits) >= 10 else ""


def phones_match(a, b):
    na, nb = normalize_phone_br(a), normalize_phone_br(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    # tolera o nono dígito: compara DDD + últimos 8 dígitos
    return na[-8:] == nb[-8:] and na[2:4] == nb[2:4]


def _plain(text):
    text = unicodedata.normalize("NFKD", (text or "").lower())
    return "".join(c for c in text if not unicodedata.combining(c))


# Intenção -> (categoria de triagem, prioridade)
INTENTS = {
    "confirmar": ("agendamento", "normal"),
    "cancelar": ("agendamento", "alta"),
    "remarcar": ("agendamento", "alta"),
    "agendar": ("agendamento", "normal"),
    "preco": ("orcamento", "normal"),
    "convenio": ("convenio", "normal"),
    "urgencia": ("urgencia", "urgente"),
    "humano": ("outro", "alta"),
    "opt_out": ("outro", "normal"),
    "endereco_horario": ("duvida", "normal"),
    "saudacao": ("duvida", "normal"),
    "outro": ("outro", "normal"),
}

CATEGORY_LABELS = {
    "agendamento": "Agendamento", "orcamento": "Orçamento",
    "duvida": "Dúvida", "urgencia": "Urgência/dor",
    "convenio": "Convênio", "outro": "Outro",
}
DEMAND_STATUS = ["nova", "em_atendimento", "aguardando_paciente",
                 "resolvida", "cancelada"]
OPPORTUNITY_STATUS = ["novo", "aguardando_avaliacao", "enviado",
                      "negociando", "aprovado", "perdido"]


def classify_intent(text, button_id=""):
    """Classifica a intenção em pt-BR (regras, sem LLM).

    Retorna (intent, appointment_id_ou_None). Botões interativos têm ids
    como 'confirmar:123', 'cancelar:123', 'remarcar:123'.
    """
    bid = (button_id or "").strip().lower()
    m = re.fullmatch(r"(confirmar|cancelar|remarcar):(\d+)", bid)
    if m:
        return m.group(1), int(m.group(2))
    if bid in ("confirmar", "cancelar", "remarcar", "humano"):
        return bid, None

    t = " " + _plain(text).strip() + " "
    if re.search(r"\b(parar|sair|cancelar inscricao|nao quero receber|"
                 r"remover meu numero|descadastrar)\b", t):
        # "cancelar" sozinho é cancelar consulta; opt-out exige contexto
        if "consulta" not in t and "horario" not in t and "agendamento" not in t:
            return "opt_out", None
    if re.search(r"\b(dor|doendo|urgencia|urgente|emergencia|inchad|"
                 r"sangrando|sangramento|quebrou|fratura|abscesso|febre)\b", t):
        return "urgencia", None
    if re.search(r"\b(atendente|humano|pessoa de verdade|falar com alguem|"
                 r"recepcao|secretaria)\b", t):
        return "humano", None
    if re.search(r"\b(confirmo|confirmar|confirmado|estarei ai|vou sim|"
                 r"pode confirmar)\b", t):
        return "confirmar", None
    if re.search(r"\b(remarcar|reagendar|mudar o horario|trocar o horario|"
                 r"outro dia|outro horario)\b", t):
        return "remarcar", None
    if re.search(r"\b(cancelar|cancela|nao vou poder|nao poderei|desmarcar)\b", t):
        return "cancelar", None
    if re.search(r"\b(quanto custa|quanto e|preco|valor|orcamento|"
                 r"quanto fica|tabela de preco)\b", t):
        return "preco", None
    if re.search(r"\b(convenio|plano de saude|aceita o|atende pelo)\b", t):
        return "convenio", None
    if re.search(r"\b(agendar|marcar|consulta|horario disponivel|"
                 r"tem horario|encaixe|avaliacao)\b", t):
        return "agendar", None
    if re.search(r"\b(endereco|onde fica|como chego|horario de funcionamento|"
                 r"que horas abre|que horas fecha|abre|fecha|estacionamento)\b", t):
        return "endereco_horario", None
    if re.search(r"\b(oi|ola|bom dia|boa tarde|boa noite|tudo bem)\b", t):
        return "saudacao", None
    return "outro", None


class WhatsAppSender:
    """Envio pela Cloud API; simulado quando faltam credenciais.

    `transport` é injetável para testes: callable(url, headers, payload_dict)
    -> dict de resposta da Graph API.
    """

    def __init__(self, token="", phone_number_id="", api_version="v22.0",
                 transport=None):
        self.token = token or ""
        self.phone_number_id = phone_number_id or ""
        self.api_version = api_version or "v22.0"
        self.transport = transport or self._http_transport

    # A Cloud API só aceita texto livre dentro da janela de 24h.
    needs_window = True

    @property
    def configured(self):
        return bool(self.token and self.phone_number_id)

    @property
    def mode(self):
        return "cloud" if self.configured else "simulado"

    @staticmethod
    def _http_transport(url, headers, payload):
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"),
            headers={**headers, "Content-Type": "application/json"},
            method="POST")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:500]
            raise RuntimeError(f"Graph API {exc.code}: {detail}") from exc

    def _send(self, payload):
        if not self.configured:
            return {"status": "simulada", "wamid": None, "payload": payload}
        url = (f"https://graph.facebook.com/{self.api_version}/"
               f"{self.phone_number_id}/messages")
        headers = {"Authorization": f"Bearer {self.token}"}
        result = self.transport(url, headers, payload)
        wamid = None
        try:
            wamid = result["messages"][0]["id"]
        except (KeyError, IndexError, TypeError):
            pass
        return {"status": "enviada", "wamid": wamid, "payload": payload}

    def send_text(self, phone, body):
        return self._send({
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": normalize_phone_br(phone), "type": "text",
            "text": {"body": body}})

    def send_buttons(self, phone, body, buttons):
        """buttons: lista de (id, título) — máximo 3, título até 20 chars."""
        return self._send({
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": normalize_phone_br(phone), "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body},
                "action": {"buttons": [
                    {"type": "reply",
                     "reply": {"id": bid, "title": title[:20]}}
                    for bid, title in buttons[:3]]}}})

    def send_template(self, phone, template_name, language="pt_BR",
                      params=None):
        components = []
        if params:
            components.append({
                "type": "body",
                "parameters": [{"type": "text", "text": str(p)}
                               for p in params]})
        return self._send({
            "messaging_product": "whatsapp", "recipient_type": "individual",
            "to": normalize_phone_br(phone), "type": "template",
            "template": {"name": template_name,
                         "language": {"code": language},
                         "components": components}})


class GatewaySender:
    """Envio pelo gateway QR (whatsapp_gateway/: Baileys, dispositivo
    vinculado, igual ao bot da manutenção). NÃO é a API oficial: serve para
    teste/uso interno. Sem janela de 24h nem templates; botões viram texto
    ("responda CONFIRMAR, REMARCAR ou CANCELAR"), que o classificador entende.

    `transport` é injetável para testes: callable(method, path, payload) ->
    dict de resposta do gateway.
    """

    needs_window = False
    mode = "qr"

    def __init__(self, url, token, transport=None):
        self.url = (url or "").rstrip("/")
        self.token = token or ""
        self.transport = transport or self._http_transport

    @property
    def configured(self):
        return bool(self.url and self.token)

    def _http_transport(self, method, path, payload=None):
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.url + path, data=data, method=method,
            headers={"X-Gateway-Token": self.token,
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read().decode("utf-8")).get("erro", "")
            except ValueError:
                detail = ""
            raise RuntimeError(f"gateway {exc.code}: {detail}") from exc

    # --- conexão (página WhatsApp → Conexão) ---
    def status(self):
        try:
            st = self.transport("GET", "/status")
        except Exception as exc:  # contêiner parado, rede etc.
            return {"status": "gateway fora do ar", "qr": None, "me": None,
                    "erro": str(exc)}
        qr = st.get("qr") or None
        if qr and not str(qr).startswith("data:image/png;base64,"):
            qr = None
        return {"status": st.get("status", "?"), "qr": qr,
                "me": st.get("me"), "erro": st.get("erro")}

    def pair(self, phone):
        return self.transport("POST", "/pair",
                              {"phone": normalize_phone_br(phone)}).get("code")

    def logout(self):
        return self.transport("POST", "/logout", {})

    # --- envio (mesma interface do WhatsAppSender) ---
    def send_text(self, phone, body):
        r = self.transport("POST", "/send",
                           {"to": normalize_phone_br(phone), "text": body})
        return {"status": "enviada", "wamid": r.get("id"),
                "payload": {"to": phone, "text": body}}

    def send_buttons(self, phone, body, buttons):
        options = [title.upper() for _bid, title in buttons[:3]]
        if len(options) > 1:
            hint = ", ".join(options[:-1]) + " ou " + options[-1]
        else:
            hint = "".join(options)
        return self.send_text(phone, f"{body}\n\nResponda {hint}.")

    def send_template(self, phone, template_name, language="pt_BR",
                      params=None):
        body = " · ".join(str(p) for p in (params or [])) or template_name
        return self.send_text(phone, body)


def sender_from_env():
    """Cloud API se houver credenciais da Meta; senão, gateway QR se houver
    token do gateway; senão, modo simulado (nada sai)."""
    cloud = WhatsAppSender(
        token=os.environ.get("WHATSAPP_TOKEN", ""),
        phone_number_id=os.environ.get("WHATSAPP_PHONE_NUMBER_ID", ""),
        api_version=os.environ.get("WHATSAPP_API_VERSION", "v22.0"))
    if cloud.configured:
        return cloud
    gateway = GatewaySender(os.environ.get("WHATSAPP_GATEWAY_URL", ""),
                            os.environ.get("WHATSAPP_GATEWAY_TOKEN", ""))
    return gateway if gateway.configured else cloud


def llm_reply(text, context):
    """Ponto de extensão opcional para LLM (desligado por padrão).

    Para ativar no futuro: WHATSAPP_LLM_ENABLED=1 + WHATSAPP_LLM_API_KEY no
    .env do servidor e implementar a chamada aqui, mantendo os guardrails
    (sem diagnóstico, preço só com avaliação, sempre oferecer humano).
    Retornando None, o motor de intenções responde.
    """
    if os.environ.get("WHATSAPP_LLM_ENABLED", "0") != "1":
        return None
    if not os.environ.get("WHATSAPP_LLM_API_KEY"):
        return None
    return None  # implementação futura; fluxo determinístico assume

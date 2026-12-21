# Roadmap — achados e self-tests

Registro por bloco do que foi implementado, como foi testado
(self-test a cada avanço), bugs achados/corrigidos, decisões,
limitações e pendências. Atualizar a cada bloco entregue.

## Bloco 1 — Segurança/base (2026-12-20)

### Achado inicial

- Base: `main` no commit `253ae9a` do repo
  `gthiemann/software-clinica-odontologica` (Flask/SQLAlchemy,
  `app.py` monolítico com 1794 linhas, `whatsapp.py`, `templates/`,
  `tests/`).
- Suíte inicial: **25 testes passando** (pytest, SQLite temporário).
- As imagens binárias do site não vieram na sincronização local
  desta cópia de trabalho — **não apagar do repositório**; `site/` e
  `whatsapp_gateway/` não foram tocados neste bloco.
- Já existiam e foram reaproveitados: `AuditLog` (cobertura parcial,
  sem tela), limite de login no banco, `session_version`, QR com
  `segno`, migração leve `_ensure_columns`, `deploy/backup-db.sh`
  (dump local diário com retenção fixa de 30 dias, sem cópia
  externa, sem criptografia e sem teste de restauração).

### Implementado

1. **Backup externo automatizado e testado**
   - `deploy/backup-db.sh` estendido: retenção configurável
     (`BACKUP_RETENTION_DAYS`), pasta local configurável
     (`BACKUP_DIR`), cópia externa por `BACKUP_EXTERNAL_DEST`
     (pasta local/montada via `cp` ou `usuario@host:/caminho` via
     `rsync`/`scp` com a chave SSH do servidor, sem credencial no
     código), criptografia opcional por env (GPG com chave pública
     `BACKUP_GPG_RECIPIENT` ou openssl AES-256 com frase-senha em
     arquivo `chmod 600` `BACKUP_ENCRYPTION_PASSPHRASE_FILE`; com
     criptografia só o arquivo cifrado fica em disco), checksum
     `.sha256` ao lado, `gzip -t` de conferência, trava `flock`
     contra execuções simultâneas, aviso quando não há destino
     externo. `--instalar` agenda o cron (`BACKUP_CRON_SCHEDULE`,
     padrão 03:12 diário).
   - Novo `deploy/testar-restauracao.sh`: confere checksum,
     descriptografa (`.enc`/`.gpg`), restaura num banco temporário
     `clinica_restore_test_*` no contêiner do PostgreSQL, imprime
     contagens das tabelas principais e apaga o banco temporário
     (`--manter` para inspeção). Nunca escreve no banco de produção.
   - README: seção "Segurança (Bloco 1)" com passo a passo
     (configurar, rodar, cron, testar restauração, restauração de
     emergência) e variáveis novas na tabela e no `.env.example`.
2. **2FA TOTP por usuário** (stdlib: `hmac`/`hashlib`/`base64`,
   RFC 6238, sem dependência nova)
   - Ativação em **Minha conta** (`/minha-conta`): confirma senha,
     QR `otpauth://` via `segno` + segredo manual mostrados só
     durante a ativação (segredo fica na sessão até confirmar com
     um código válido; ativação abandonada não grava nada).
   - 8 códigos de recuperação de uso único, mostrados uma vez,
     guardados só como hash SHA-256; regeneráveis e desativação do
     2FA exigem senha + código.
   - Login com 2FA ativo pede o segundo fator em `/login/2fa`
     (sessão só nasce depois; pendência expira em 5 min; falhas
     contam no mesmo limite de 8/10 min; mesmo código TOTP não
     entra duas vezes — antirreplay por contador).
   - Admin reseta o 2FA de outro usuário em **Usuários → Resetar
     2FA** (auditado, sessões da pessoa encerradas).
   - Colunas novas em `users` via migração leve idempotente
     (`totp_secret`, `totp_enabled`, `totp_enabled_at`,
     `totp_recovery_hashes`, `totp_last_counter`), compatível com
     PostgreSQL e SQLite.
3. **Auditoria ampliada**
   - `AuditLog` ganhou coluna `details` (migração leve) e índices
     (`created_at`, `user_id`, `action`, `entity`).
   - Cobertura nova onde faltava, sem duplicar a existente: login
     (com/sem 2FA), falha de 2FA, logout, ativar/desativar/resetar
     2FA e gerar códigos de recuperação, visualizar paciente,
     visualizar financeiro, visualizar etiqueta de estoque,
     responder/automação/status de oportunidade no WhatsApp, envio
     de confirmação (individual e em lote), exportação; criação de
     usuário passou a registrar o id e o perfil.
   - Tela `/auditoria` só admin: filtros por usuário, ação (contém),
     entidade e período (datas locais de São Paulo convertidas para
     o UTC gravado), paginação de 50, horário exibido em
     America/Sao_Paulo.
4. **Exportação completa testada**
   - `GET /exportar` só admin gera `loddi-exportacao-AAAAMMDD-HHMM.zip`
     com CSVs (`;`, UTF-8 com BOM, valores em centavos, proteção
     contra fórmula de planilha): pacientes, anamnese, agenda,
     evoluções, orçamentos, itens, pagamentos, produtos, lotes e
     movimentos de estoque, resumo das conversas de WhatsApp (sem
     corpo das mensagens) e usuários (sem senhas/segredos de 2FA),
     mais `metadados.json` com contagens. Registrada em auditoria.
   - Menu ganhou Auditoria/Exportar dados (admin) e Minha conta.

### Self-tests (números)

- Novos: `tests/test_roadmap1_seguranca.py` com **9 testes**
  cobrindo TOTP (vetor da RFC 6238 + antirreplay), ativar 2FA,
  login com/sem código, código errado, replay, recuperação de uso
  único, reset pelo admin (e 403 para não-admin), desativar,
  auditoria (registro, filtros, paginação, 403 não-admin),
  exportação (zip válido relido com contagens, metadados, nenhum
  segredo no zip, só admin), backup externo criptografado +
  retenção + teste de restauração (docker simulado por stub) e
  migração leve em banco antigo sem as colunas novas (duas subidas).
- Suíte completa: **25 → 34 testes, todos passando**.
- Smoke HTTP via test client: **25/25 rotas** (login, dashboard,
  pacientes, prontuário, agenda, orçamentos, financeiro, estoque,
  WhatsApp, usuários, minha conta/senha, auditoria, exportar,
  ativação de 2FA e login com segundo fator) + servidor real
  subindo e respondendo `/saude` e `/login`.
- Scripts: `bash -n` nos dois; ramo GPG do backup exercitado à mão
  com chave descartável (cifrou, copiou para o externo e abriu);
  ramo openssl + cópia externa local + retenção + restauração
  cobertos pelo teste automatizado com stub do docker.
- Dockerfile conferido: copia `app.py`, `whatsapp.py`, `templates/`
  e `static/` — os templates novos entram por `templates/`, nenhum
  módulo Python novo foi criado, e `deploy/`/`docs/` não entram na
  imagem (correto: backup roda no servidor, fora do contêiner).
  Nenhuma alteração necessária.

### Bugs achados/corrigidos

- Nenhum bug pré-existente foi encontrado nos fluxos tocados; a
  suíte original seguiu verde sem ajustes nos testes antigos.
- Lacunas corrigidas (não eram bugs, era cobertura faltante):
  auditoria sem tela e sem registro de login/exportação/resposta
  de WhatsApp; backup sem cópia externa, sem criptografia e sem
  teste de restauração; criação de usuário auditada sem o id.

### Decisões

- TOTP implementado com a stdlib dentro do `app.py` (padrão
  monolítico atual), sem dependência nova; janela de ±1 período
  para relógio do celular, com antirreplay por contador.
- Segredo do 2FA só é gravado após confirmação com código válido;
  códigos de recuperação só como hash; exportação nunca inclui
  senhas, segredos de 2FA nem corpo de mensagens de WhatsApp.
- Ativar/desativar 2FA e reset pelo admin encerram as outras
  sessões (`session_version`), para o segundo fator valer de fato.
- Backup: um único script estendido em vez de um segundo script
  paralelo; destino externo e criptografia 100% por variável de
  ambiente; retenção remota não é apagada pelo script (evitar
  apagar arquivo em servidor de terceiros por engano).
- Exportação em CSV `;` + BOM para abrir direto no Excel pt-BR.

### Limitações

- Backup/restauração não foram exercitados contra o PostgreSQL de
  produção nem contra um destino externo real (sem acesso ao
  servidor nesta cópia): validados com stub do docker, openssl e
  GPG locais. O primeiro uso no servidor deve seguir o passo a
  passo do README e rodar `testar-restauracao.sh` na hora.
- Cópia externa remota (`rsync`/`scp`) depende da chave SSH já
  configurada no servidor para o destino; não há suporte a nuvem
  com credencial própria (S3 etc.) neste bloco.
- 2FA é opcional por usuário (não há imposição por perfil ainda);
  quem perde celular + códigos depende do reset por um admin.
- Auditoria registra visualizações de paciente/prontuário/financeiro
  e ações de escrita; não registra listagens (agenda, pacientes,
  estoque) nem o conteúdo alterado (antes/depois).
- Exportação é fotografia legível para portabilidade/LGPD; não é
  formato de reimportação e não substitui o backup do banco.

### Pendências de Guilherme

1. **Destino do backup externo**: definir para onde a cópia sai do
   servidor (pasta montada/mídia externa ou outro servidor via
   SSH), preencher `BACKUP_EXTERNAL_DEST` no `.env` do servidor,
   decidir a criptografia (frase-senha em arquivo ou GPG — guardando
   a cópia fora do servidor), rodar `bash deploy/backup-db.sh`,
   instalar o cron e rodar `bash deploy/testar-restauracao.sh`.
2. **Ativar o 2FA** em Minha conta para o admin e orientar a equipe
   (começando por quem acessa prontuário), guardando os códigos de
   recuperação fora do computador.
3. Conferir a tela `/auditoria` e baixar uma exportação de teste
   para validar o formato no Excel/planilha da clínica.

## Bloco 2 — Dinheiro/documento (2026-12-20)

### Achado inicial

- Base: Bloco 1 entregue, **34 testes passando**, `app.py` com
  2366 linhas. `site/` e `whatsapp_gateway/` não foram tocados.
- `Payment` existente é só recebimento já baixado (não há "conta a
  receber"): a cobrança Pix pendente e o saldo do orçamento passam
  a ser os "pagamentos em aberto" da conciliação.
- `docker-compose.yml` lista as variáveis do app uma a uma: sem
  acrescentar as novas lá, o `.env` não chegaria ao contêiner —
  acrescentadas (20 variáveis `PIX_*`/`NFSE_*`/`SIGNATURE_*`).
- `fmt_money` não tratava valor negativo (nunca houve): débito de
  extrato sairia "R$ -81,50" para −8050 centavos. Corrigido com
  teste de regressão.
- Havia um servidor de smoke esquecido do Bloco 1 escutando na
  porta 18099 com código antigo em memória (respondia `/saude` mas
  404 nas rotas novas); encerrado antes do smoke deste bloco.

### Implementado

1. **Pix** (`PixCharge`, telas `/pix`, `/pix/<id>`, pública
   `/cobranca/<txid>`, webhook `/webhooks/pix`)
   - Cobrança vinculada a paciente/orçamento (valor vazio = saldo
     do orçamento), vencimento, descrição, status
     pendente/paga/cancelada/erro (+ selo "vencida"), tela
     imprimível com QR (`segno`), copia-e-cola e link
     compartilhável (txid aleatório de 64 bits; a página pública
     mostra só clínica/valor/vencimento/QR).
   - **Manual**: BR Code EMV gerado localmente com `PIX_KEY` +
     `PIX_MERCHANT_NAME/CITY` (nome/cidade sem acento, 25/15
     caracteres, txid, valor, CRC16-CCITT-FALSE implementado na
     stdlib). Baixa por confirmação manual (admin/financeiro) ou
     conciliação.
   - **Provedor** (`PIX_PROVIDER/API_URL/API_TOKEN`): cliente HTTP
     genérico `provider_http_json` (urllib, JSON, Bearer, timeout
     `INTEGRATION_HTTP_TIMEOUT`) — `POST /charges`,
     `GET /charges/{id}` (consultar), reenviar em erro. Webhook
     **fail-closed**: sem `PIX_WEBHOOK_SECRET` → 503; segredo errado
     (`X-Webhook-Secret` ou HMAC `X-Signature: sha256=...`) → 403;
     valor divergente → 409 sem baixar; cobrança desconhecida →
     404. Baixa idempotente nos três caminhos (manual, webhook,
     conciliação/consulta): cria um único `Payment`, auditado.
2. **Conciliação** (`BankStatementEntry`, `/conciliacao`, só
   admin/financeiro)
   - Importação OFX (SGML, `STMTTRN/FITID`) e CSV com cabeçalho
     `data;descricao;valor` (sinal ou sufixo D/C), parse só com
     stdlib, limite de 5 MB. Fingerprint SHA-256 (com ocorrência no
     arquivo) impede duplicar ao reimportar o mesmo extrato sem
     fundir dois lançamentos idênticos do mesmo arquivo.
   - Casamento sugerido por valor/data/descrição (nome do paciente
     e txid/referência no extrato pontuam) contra cobrança Pix
     pendente, orçamento com saldo (parcial permitido) e
     recebimento já registrado ainda não conciliado (só vincula,
     sem duplicar). Confirmar baixa/vincula; ignorar/reabrir;
     relatório pendentes/conciliados/ignorados com totais.
     Candidatos montados uma vez por tela (sem N+1).
3. **NFS-e** (`NfseInvoice`, `/nfse`, só admin/financeiro)
   - Fila a partir de pagamento/orçamento: tomador (nome/CPF-CNPJ/
     e-mail, padrão do paciente), serviço, valor, ISS % configurável
     (guardado em bps, ISS em centavos calculado), código de
     serviço e município por env/formulário.
   - **Sem provedor**: fica pendente na fila manual; "enviar" avisa
     e não inventa envio; registro de número/código manual marca
     autorizada. **Com provedor** (`NFSE_PROVIDER/API_URL/TOKEN` +
     `NFSE_CLINIC_CNPJ`, `NFSE_CLINIC_MUNICIPAL_REGISTRATION`):
     `POST /invoices`, `GET /invoices/{id}`, `POST
     /invoices/{id}/cancel`, status
     pendente/enviada/autorizada/erro/cancelada, tentativas e
     retry. Cliente testado com mock (monkeypatch), sem rede.
4. **Assinatura eletrônica** (`SignableDocument`, `/assinaturas`,
   pública `/assinar/<token>`)
   - Termo de consentimento a partir de modelo, orçamento gerado
     dos itens/total, ou texto livre; hash SHA-256 do conteúdo;
     token de uso único guardado só como hash, expira em
     `SIGNATURE_LINK_DAYS` (padrão 7, máx. 30), link mostrado uma
     vez (gerar novo invalida o anterior), cancelamento.
   - Página pública mostra documento + hash + aviso de que é
     **aceite eletrônico registrado, não assinatura qualificada
     ICP-Brasil** (também no texto do documento); aceite com
     nome/CPF digitados (CPF validado por dígito verificador),
     registro de IP/data/hora/user-agent, trilha de auditoria na
     tela do documento. Reuso/expiração/cancelamento negados
     (410/404 conforme o caso).
   - **Provedor externo** (`SIGNATURE_PROVIDER/API_URL/TOKEN`):
     `POST /documents` devolve `sign_url`, exibido na tela; se o
     provedor falhar, o aceite interno é gerado mesmo assim e o
     erro fica registrado.
5. **Transversal**: menu e atalhos (orçamento → Pix/assinatura/
   NFS-e; financeiro → Pix/conciliação/NFS-e e "emitir NFS-e" por
   recebimento), auditoria em todas as ações novas, exportação
   ganhou `pix_cobrancas.csv`, `conciliacao_extrato.csv`,
   `nfse.csv` e `assinaturas.csv` (sem token do link, sem
   IP/user-agent), README com seção "Dinheiro/documento (Bloco 2)"
   e passo a passo de ativação, `.env.example` com as variáveis
   novas. Tabelas novas via `create_all` (migração leve idempotente
   existente; nenhuma coluna nova em tabela antiga). Nenhum módulo
   Python novo: Dockerfile inalterado (`app.py` + `templates/`
   já copiados).

### Self-tests (números)

- Novos: `tests/test_roadmap2_dinheiro.py` com **14 testes**:
  BR Code (vetor CRC-16/CCITT-FALSE `"123456789" → 29B1`, estrutura
  EMV, CRC do payload), cobrança manual + página pública + baixa
  manual idempotente, Pix sem configuração não cria cobrança,
  webhook (503 sem segredo, 403 segredo errado, baixa, replay
  idempotente, 409 valor divergente, assinatura HMAC), provedor Pix
  com mock (criar/consultar/baixar, erro 500 + retry), parse
  OFX/CSV + `fmt_money` negativo, conciliação (importar, reimportar
  sem duplicar, sugestão com motivos, confirmar baixando a
  cobrança, replay sem duplicar, ignorar/reabrir, CSV), perfis
  (recepção 403 em conciliação/NFS-e, 200 em Pix), NFS-e fila
  manual (enviar sem provedor fica pendente, número manual,
  cancelar), NFS-e provedor com mock (enviar→enviada,
  consultar→autorizada, cancelar no provedor, erro 422 + retry),
  assinatura (link, hash, token fora do banco, CPF inválido negado,
  aceite com IP/UA, reuso negado, disclaimer), expiração 410 +
  novo link invalidando o antigo + documento de orçamento,
  provedor de assinatura com mock + fallback interno, exportação
  com os CSVs novos e sem o token.
- Suíte completa: **34 → 48 testes, todos passando**.
- Smoke HTTP via test client: **30/30 rotas** (existentes: saúde,
  login, dashboard, pacientes, prontuário, agenda, orçamentos,
  financeiro, estoque, WhatsApp, usuários, minha conta/senha,
  auditoria, exportar; novas: Pix lista/detalhe/pública,
  conciliação, NFS-e, assinaturas lista/detalhe/pública, webhook
  Pix sem segredo → 503).
- Servidor real (`python app.py`, SQLite temporário): `/saude` 200,
  `/login` 200, `/pix` sem login → 302 para login, webhook sem
  segredo → 503.
- Migração: cópia do banco sem as 4 tabelas novas subiu duas vezes,
  criou `pix_charges`, `bank_statement_entries`, `nfse_invoices`,
  `signable_documents` e preservou os dados existentes.

### Bugs achados/corrigidos

- `fmt_money` com negativo (ver achado inicial) — corrigido.
- Sugestões de conciliação faziam uma consulta de saldo por
  orçamento **por lançamento** (N+1 quadrático numa tela de extrato
  mensal); candidatos agora são montados uma vez por requisição,
  com soma de pagamentos agrupada.
- Nenhum bug pré-existente nos fluxos antigos: a suíte do Bloco 1
  seguiu verde sem ajustes nos testes antigos.

### Decisões

- Tudo no `app.py` monolítico e só stdlib (urllib/re/hashlib),
  sem dependência nova, seguindo o padrão dos blocos anteriores.
- Contrato de provedor **genérico e documentado** (JSON + Bearer)
  em vez de fingir integração com um provedor específico: nenhum
  provedor foi contratado nem escolhido; provedor real com formato
  próprio exige adaptador (dito no README antes da contratação).
- "Pagamento em aberto" da conciliação = cobrança Pix pendente ou
  saldo de orçamento; recebimento já registrado casa por vínculo
  (sem duplicar), que é o fluxo do Pix manual confirmado na mão.
- Token de assinatura só como hash e link mostrado uma vez
  (regenerável), em vez de guardar o token em claro para reexibir.
- Página pública da cobrança usa o txid aleatório como link (ele
  já vai no payload que o paciente recebe) e expõe o mínimo.
- ISS guardado em basis points inteiros; valores sempre em
  centavos inteiros, como o restante do sistema.

### Limitações

- Pix manual não tem confirmação automática do banco (baixa manual
  ou conciliação); vencimento do BR Code estático é informativo —
  cobrança "vencida" continua pagável pelo QR.
- Nenhum provedor real foi testado (sem credencial/contratação):
  Pix/NFS-e/assinatura externos validados só com mock do cliente
  HTTP genérico. Reenviar NFS-e "enviada" pode duplicar no
  provedor se ele não deduplicar pelo `external_id` enviado.
- Status de assinatura feita no provedor externo não volta por
  webhook (conferir no provedor); aceite interno não é assinatura
  qualificada ICP-Brasil nem substitui validação jurídica do termo.
- Conciliação casa créditos com recebimentos; débitos só podem ser
  ignorados (sem contas a pagar neste bloco). CSV exige cabeçalho
  reconhecível; OFX de banco com formato exótico pode precisar de
  ajuste no parser. Upload limitado a 5 MB (413 acima disso).
- IP do aceite usa o primeiro `X-Forwarded-For` quando presente
  (atrás do proxy reverso); é registro declarativo, não prova
  forense. Modelo de termo de consentimento é ponto de partida e
  precisa de validação do responsável técnico por procedimento.

### Pendências de Guilherme

1. **Pix manual (sem contratar nada)**: informar/preencher no
   `.env` do servidor `PIX_KEY` (chave Pix da clínica),
   `PIX_MERCHANT_NAME` e `PIX_MERCHANT_CITY`, subir o app e testar
   uma cobrança de valor baixo pagando pelo próprio banco,
   conferindo nome/valor e a baixa manual/conciliação.
2. **Pix com baixa automática (opcional)**: decidir se contrata um
   provedor/PSP Pix e qual; com ele, preencher
   `PIX_PROVIDER/API_URL/API_TOKEN`, gerar `PIX_WEBHOOK_SECRET`,
   cadastrar o webhook `PUBLIC_URL/webhooks/pix` no provedor e
   confirmar se o formato dele bate com o contrato genérico do
   README (senão, adaptador antes de assinar).
3. **NFS-e**: dados fiscais validados com a contabilidade —
   alíquota de ISS (`NFSE_ISS_PERCENT`), código do serviço
   (`NFSE_SERVICE_CODE`), código IBGE do município
   (`NFSE_MUNICIPALITY_CODE`), CNPJ e inscrição municipal
   (`NFSE_CLINIC_CNPJ`, `NFSE_CLINIC_MUNICIPAL_REGISTRATION`); e
   decidir entre fila manual (portal da prefeitura) ou contratar
   agregador (`NFSE_PROVIDER/API_URL/API_TOKEN`, conferindo o
   contrato/adaptador).
4. **Assinatura**: validar o modelo do termo de consentimento com
   o responsável técnico (adaptar por procedimento) e decidir se o
   aceite interno basta ou se contrata provedor de assinatura
   (`SIGNATURE_PROVIDER/API_URL/API_TOKEN`), sabendo que o interno
   não é ICP-Brasil.
5. Testar a conciliação com um extrato real (OFX/CSV) do banco da
   clínica e conferir as sugestões de casamento com recebimentos
   de verdade antes de usar no fechamento do mês.

## Bloco 3 — Convênio sem glosa evitável (2026-12-20)

### Achado inicial

- Base: Blocos 1–2 entregues, **48 testes passando** (conferido no
  início do bloco), `app.py` monolítico. `site/` e
  `whatsapp_gateway/` não foram tocados; nenhum push.
- Paciente já tinha `payer_type`/`insurer` (texto livre)/
  `insurer_card`, sem validade da carteirinha, plano nem vínculo com
  cadastro de operadora; orçamento não tinha operadora nem código
  TUSS no item; `Payment` já aceitava forma "Convênio" (reaproveitada
  na baixa). `CLINIC_INSURERS` (texto do WhatsApp) continua como está.
- Pesquisa TISS (web, sintetizada): o padrão ANS tem componentes
  versionados separadamente; o de comunicação estava em 04.03.00 nas
  fontes de 2026 consultadas, a versão usada é a acordada entre
  prestador e operadora, lote de guias leva até 100 guias do mesmo
  tipo e a guia de tratamento odontológico é a de
  autorização/cobrança odonto. Daí o XML sintetizado
  `mensagemTISS/cabecalho/prestadorParaOperadora/loteGuias/
  guiasTISS/guiaOdontologia` com versão configurável
  (`TISS_VERSION`, padrão 4.03.00) — sem fingir validação de XSD.

### Implementado

1. **Operadoras e tabelas** (`InsuranceOperator`,
   `InsuranceProcedure`, telas `/convenios` e `/convenios/<id>`)
   - Nome, registro ANS, código do prestador na operadora, portal,
     exige autorização prévia, prazos em dias (validade da
     autorização, envio da guia, recurso de glosa), carências/
     observações, documentos exigidos, ativa/inativa.
   - Tabela de procedimentos por operadora (código TUSS, descrição,
     valor em centavos, ativo): CRUD com duplicado ativo recusado,
     edição de valor/descrição/ativo e **importação CSV**
     `codigo_tuss;descricao;valor` (upsert).
   - Vínculos: paciente ganhou `insurer_operator_id`,
     `insurer_card_expiry` e `insurer_plan` (select de operadora no
     cadastro sincroniza o texto legado `insurer`); orçamento e
     agendamento ganharam `insurer_operator_id` (select ou herdado
     do paciente); item de orçamento ganhou `tuss_code` (campo no
     formulário e na tela do orçamento). Migração leve idempotente
     (`_ensure_columns`) + tabelas novas via `create_all`, PG/SQLite.
2. **Elegibilidade e autorização** (`EligibilityCheck`,
   `AuthorizationRequest`, tela `/convenios/autorizacoes`)
   - Registro manual de verificação (data/hora, resultado
     elegível/inelegível/erro, protocolo, detalhes) e de solicitação
     (operadora, paciente, orçamento/atendimento, TUSS, quantidade,
     status, número da guia/senha, protocolo, validade — padrão pelo
     prazo da operadora), com atualização manual do retorno.
   - **API genérica configurável** `INSURANCE_API_URL/TOKEN`
     (contrato documentado no README: `POST /eligibility`,
     `POST /authorizations`, `GET /authorizations/{id}`, JSON +
     Bearer via `provider_http_json`): resultado/status/guia/
     protocolo/validade preenchidos da resposta; erro da API fica
     registrado como status `erro`, sem inventar autorização. Sem
     API, pedir "consultar pela API" avisa e registra manual.
   - Alertas de autorização vencendo/vencida (janela
     `INSURANCE_ALERT_DAYS`, padrão 7) na tela, em `/convenios` e
     como contagem no menu.
3. **Guia GTO/TISS** (`InsuranceGuide`/`InsuranceGuideItem`, telas
   `/convenios/guias` e `/convenios/guias/<id>`)
   - Geração a partir de orçamento autorizado (itens copiados com
     TUSS; botão "Gerar guia de convênio" no orçamento), de
     atendimento ou manual, vinculada a operadora/paciente/
     autorização; número automático `GTO-000001` ou informado;
     itens editáveis enquanto rascunho/pronta (valor vazio usa a
     tabela).
   - **XML TISS odontológico** (`build_tiss_xml`, só stdlib
     ElementTree): cabeçalho da transação (tipo, sequencial, data/
     hora, prestador, registro ANS de destino, `Padrao`), lote com
     número e até 100 guias (acima disso levanta erro),
     `guiaOdontologia` com cabeçalho (registro ANS, número da guia
     do prestador), número da guia da operadora/data da autorização,
     beneficiário (carteirinha, nome, validade), contratado
     executante (código na operadora, nome, CNES), profissional
     (nome, CRO/UF, CBOS), procedimentos executados (data, tabela
     22, código/descrição TUSS, dente/face, quantidade, valores),
     total e epílogo com hash MD5 do corpo. Download por guia e
     por lote.
   - **Validação pré-envio** (`validate_insurance_guide`) com erros
     acionáveis em pt-BR: operadora inativa/sem registro ANS/sem
     código do prestador, carteirinha ausente ou vencida, paciente
     de outra operadora, sem autorização prévia (quando exigida),
     autorização vencida/negada/sem número, código TUSS ausente ou
     fora da tabela, valor divergente da tabela, quantidade
     inválida, atendimento no futuro, prazo de envio vencido e
     CNES/CRO não configurados. Guia com erro fica rascunho, não
     fecha lote e não é enviada.
4. **Lote, envio, retorno e baixa** (`InsuranceBatch`,
   `/convenios/lotes` e `/convenios/lotes/<id>`)
   - Lote por operadora com numeração automática
     (`LOTE-AAAAMM-0001`), seleção de guias livres, fechamento com
     validação de todas (bloqueia listando os erros), download do
     XML do lote, registro de envio com protocolo/data (guias viram
     "enviada") e registro de retorno manual.
   - **Importação de retorno simplificado** CSV
     (`guia;status;valor_pago;protocolo;motivo_glosa_codigo;
     motivo_glosa;valor_glosa`) ou XML
     (`<retorno><guia numero status valorPago protocolo><glosa
     codigo valor motivo/></guia></retorno>`, namespace ignorado):
     atualiza status/protocolo da guia, **baixa o recebimento**
     (cria `Payment` forma "Convênio" vinculado ao orçamento, com
     teto no total da guia), cria glosas com prazo de recurso e
     **não duplica** baixa/glosa ao reimportar o mesmo arquivo.
     Recebimento manual por guia (parcial ou total) com a mesma
     baixa e teto.
5. **Glosa e recurso** (`InsuranceGlosa`, `InsuranceAppeal`, tela
   `/convenios/glosas`)
   - Glosa com valor, código do motivo ANS, descrição, data de
     notificação e prazo de recurso calculado pelo prazo da
     operadora (editável), status e **alerta de prazo
     próximo/vencido** (tela, `/convenios` e menu). Recurso com
     texto, status rascunho/enviado/deferido/indeferido, protocolo,
     envio, resultado e valor recuperado; deferido com recuperação
     baixa o recebimento no financeiro vinculado ao orçamento.
6. **Perfis, auditoria, exportação e configuração**
   - Recepção: vê operadoras/tabelas, elegibilidade, autorização,
     guias e lotes (cria/edita guia, fecha lote). Só
     admin/financeiro: cadastrar/editar operadora e tabela,
     importar tabela/retorno, registrar envio, baixar recebimento,
     glosa/recurso. Dentista: sem acesso às telas de convênio.
     Prontuário continua só dentista/admin (testado).
   - Auditoria em todas as ações novas (operadora, tabela,
     elegibilidade, autorização, guia, validação, XML, lote, envio,
     retorno, recebimento, glosa, recurso).
   - Exportação ganhou 9 CSVs (`convenio_operadoras`,
     `convenio_tabela_procedimentos`, `convenio_elegibilidade`,
     `convenio_autorizacoes`, `convenio_guias`,
     `convenio_guia_itens`, `convenio_lotes`, `convenio_glosas`,
     `convenio_recursos_glosa`) e colunas novas em pacientes
     (operadora/validade/plano), orçamentos (operadora) e itens
     (TUSS).
   - Variáveis novas no README (tabela + seção "Convênio sem glosa
     evitável (Bloco 3)" com ativação), `.env.example` e
     `docker-compose.yml`: `INSURANCE_API_URL/TOKEN`,
     `INSURANCE_ALERT_DAYS`, `CLINIC_CNPJ`, `CLINIC_CNES`,
     `INSURANCE_PROVIDER_NAME/CRO/CRO_UF/CBOS`, `TISS_VERSION`.
     Nenhum módulo Python novo: Dockerfile inalterado (`app.py` +
     `templates/` já copiados; 8 templates novos entram por
     `templates/`).

### Self-tests (números)

- Novos: `tests/test_roadmap3_convenio.py` com **13 testes**:
  CRUD operadora/tabela + duplicado recusado + importação CSV
  (upsert) + edição de regras; paciente/orçamento vinculados
  (operadora, validade, plano, TUSS no item, texto legado
  sincronizado); elegibilidade/autorização manuais (sem API fica
  manual mesmo pedindo API, alerta de vencimento); elegibilidade/
  autorização via API com mock (criar, consultar status, erro 500
  registrado, sem rede); guia do orçamento autorizado + XML
  bem-formado relido com ElementTree conferindo campos
  obrigatórios (transação, ANS, guias prestador/operadora,
  carteirinha, beneficiário, prestador, CNES, CRO, TUSS, total,
  lote, hash); validação pré-envio pegando cada erro (sem
  autorização, autorização vencida, código fora da tabela, valor
  divergente, carteirinha ausente, carteirinha vencida, prazo de
  envio vencido, CNES/CRO não configurados); lote (criar, enviar
  antes de fechar barrado, fechar, XML do lote, enviar com
  protocolo, retorno CSV com baixa parcial + glosa, reimportação
  sem duplicar, parse do retorno XML); lote com guia inválida não
  fecha; recebimento manual com teto e baixa vinculada ao
  orçamento; glosa + recurso + prazo/alerta + deferido recuperando
  e baixando; perfis 403 (recepção sem cadastro/baixa/glosa/
  importação, dentista sem convênio, prontuário restrito);
  exportação com os 9 CSVs novos; XML unidade (escape, lote >100
  recusado).
- Suíte completa: **48 → 61 testes, todos passando**.
- Smoke HTTP via test client: **30/30 rotas** (críticas existentes:
  saúde, login, dashboard, pacientes, prontuário, agenda,
  orçamentos, financeiro, estoque, WhatsApp, usuários, minha conta,
  auditoria, exportar, Pix, conciliação, NFS-e, assinaturas; novas:
  operadoras, detalhe/tabela, autorizações, guias, guia pré-preenchida
  do orçamento, detalhe/validação da guia, XML da guia, lotes,
  detalhe do lote, XML do lote, glosas).
- Servidor real (`python app.py`, SQLite temporário): `/saude` 200,
  `/login` 200, `/convenios` sem login → 302 para login.
- Migração: banco antigo simulado (pacientes/orçamentos/itens/
  agenda sem as colunas novas, com dado) subiu **duas vezes**, criou
  as 9 tabelas `insurance_*` e as colunas novas, preservando o
  paciente e o convênio em texto livre.

### Bugs achados/corrigidos

- Nenhum bug pré-existente nos fluxos antigos: a suíte dos Blocos
  1–2 seguiu verde sem ajustes nos testes antigos.
- Durante o bloco: relações novas (`items`/`guides`/`procedures`/
  `glosas`/`appeals`, e `Budget.items`) passaram a `lazy="selectin"`
  depois que os testes expuseram `DetachedInstanceError` ao ler
  itens/total fora da sessão — também evita N+1 nas telas de
  lote/guia. Um typo de variável (`INSURANCE_PROVIDER_CB OS`) foi
  pego e corrigido antes de qualquer teste rodar sobre ele.

### Decisões

- Tudo no `app.py` monolítico e só stdlib (ElementTree/csv/hashlib),
  sem dependência nova, seguindo os blocos anteriores.
- XML TISS **sintetizado e honesto**: estrutura do padrão ANS com
  versão configurável e validação interna de bem-formado/campos,
  sem afirmar conformidade com XSD de operadora nenhuma — a
  conferência com a operadora está no README e nas pendências.
- Validação pré-envio barra fechamento/envio, mas o download do XML
  de rascunho continua permitido (para conferir o arquivo); o erro
  aparece na tela da guia e do lote.
- Baixa do convênio reutiliza `Payment` (forma "Convênio") em vez
  de criar "contas a receber" paralelo: guia parcial/paga e saldo do
  orçamento ficam consistentes com Pix/conciliação/NFS-e.
- Retorno em formato simplificado documentado (CSV/XML) em vez de
  fingir parser de demonstrativo TISS completo de cada operadora;
  reimportação idempotente por valor já recebido + glosa idêntica
  no mesmo dia.
- Recepção opera o fluxo (elegibilidade/autorização/guia/lote), mas
  dinheiro e cadastro-mestre (operadora/tabela/baixa/glosa) ficam
  com admin/financeiro, como no Bloco 2.

### Limitações

- XML não validado contra XSD/portal de operadora real; códigos de
  domínio (tipo de atendimento/faturamento = 1, tabela 22, CBOS
  padrão) e campos condicionais (situação inicial/odontograma,
  anexos, guia principal) precisam de conferência por operadora.
  O envio em si é pelo portal/API da operadora; o sistema gera o
  arquivo e registra protocolo/retorno.
- API de elegibilidade/autorização é contrato genérico documentado,
  testado só com mock; webservice TISS real (certificado, SOAP)
  exigiria adaptador por operadora.
- Tabela TUSS é manual/importada: sem download de tabela oficial,
  reajuste automático ou conferência de vigência do código na data
  do atendimento além da tabela cadastrada.
- Retorno simplificado não lê demonstrativo TISS completo
  (demonstrativoOdontologia) nem arquivo de glosa proprietário;
  recurso é controle interno — o envio do recurso é pelo canal da
  operadora.
- Alertas são visuais (menu/telas); não há e-mail/WhatsApp de
  vencimento nem tarefa agendada neste bloco.

### Pendências de Guilherme

1. **Operadoras reais**: quais convênios a Loddi atende hoje, com
   registro ANS, código do prestador (clínica) em cada contrato,
   prazos (autorização/envio/recurso), exigência de autorização
   prévia, carências e documentos exigidos — para cadastrar em
   **Convênios** (ou passar a lista para cadastro).
2. **Tabelas de procedimentos**: tabela vigente de cada operadora
   (código TUSS × valor, idealmente em planilha/CSV para importar)
   e a data do próximo reajuste.
3. **Dados do prestador para o XML**: CNES da clínica
   (`CLINIC_CNES`), CNPJ (`CLINIC_CNPJ`), nome/CRO/UF do
   profissional executante (`INSURANCE_PROVIDER_NAME/CRO/CRO_UF`) —
   preencher no `.env` do servidor; sem CNES/CRO a validação barra
   a guia.
4. **Portal/credenciais por operadora**: acesso ao portal de cada
   operadora para envio do XML e download do demonstrativo de
   retorno; confirmar com cada uma a versão TISS aceita
   (`TISS_VERSION`), se aceita lote XML ou só digitação no portal, e
   validar um XML de teste gerado pelo sistema antes do primeiro
   faturamento real. Se houver API/agregador de
   elegibilidade/autorização, credenciais vão em
   `INSURANCE_API_URL/TOKEN` (só no `.env`), conferindo o contrato
   genérico do README antes de contratar.
5. **Carteirinhas dos pacientes atuais**: número, validade e plano
   dos pacientes de convênio já cadastrados (o texto livre antigo
   continua, mas a validação usa carteirinha/validade e o vínculo
   com a operadora cadastrada).

## Bloco 4 — CRM (2026-12-21)

### Achado inicial

- Base: Blocos 1–3 entregues, **61 testes passando**, `app.py`
  monolítico. `site/` e `whatsapp_gateway/` não foram tocados.
- Orçamento não tinha dentista, origem nem etapa: conversão por
  dentista/origem exigiu colunas novas (`dentist_id`, `origin`,
  `funnel_stage`, `stage_changed_at`, `lost_reason[_text]`) com
  migração leve idempotente e preenchimento da etapa a partir do
  status legado na subida. O `status` antigo continua existindo e
  sincronizado (guia de convênio/Pix/assinatura leem ele).
- Consentimento já existia no paciente (`consent_contact`) e opt-out
  na conversa (`WaConversation.opt_out`); oportunidades do WhatsApp
  (`WaOpportunity`) já existiam e foram reaproveitadas no funil.
  Sender reaproveitado como estava (Cloud > QR > simulado).

### Implementado

1. **Funil de orçamentos** (`/crm/funil`, tela do orçamento)
   - Etapas fixas: novo, contatado, negociação, aprovado, perdido,
     concluído; mapeamento com o status legado sem quebrar nada
     (rascunho=novo, apresentado=contatado/negociação,
     aprovado=aprovado/concluído, recusado/expirado=perdido).
   - Quadro por etapa com quantidade e valor total, tempo parado na
     etapa, mover etapa (funil e orçamento), motivo de perda
     obrigatório (preço, sem resposta, fez em outro lugar, adiou,
     convênio não cobriu, medo/desconforto, outro + texto livre) e
     histórico de etapas (`budget_stage_events`).
   - Dentista responsável e origem (balcão/WhatsApp/indicação/
     Instagram/convênio/recall/outro) na criação e na tela do
     orçamento; oportunidades abertas do WhatsApp listadas no funil
     como pré-orçamento, com follow-up vencido em destaque.
   - Tarefas/follow-up (`crm_tasks`) com responsável e vencimento,
     criar/concluir/cancelar, atrasadas em destaque no funil, no
     orçamento e na contagem de alertas do menu.
   - Conversão por período (padrão 90 dias), dentista e origem
     (chegou a aprovado/concluído pelo histórico ou etapa atual,
     p/ legado), com valor convertido.
   - Alerta de orçamento parado em etapa aberta há mais de
     `CRM_STALE_BUDGET_DAYS` (padrão 7): funil, `/crm` e menu.
2. **Recall/resgate consentido** (`/crm`, `/crm/campanhas/<id>`)
   - Segmentos calculados: última visita há mais de
     `CRM_RECALL_MONTHS` meses sem consulta futura; orçamento
     aprovado sem agendar; orçamento parado; falta nos últimos
     `CRM_NO_SHOW_DAYS` dias sem remarcar (e sem ter voltado);
     aniversário nos próximos `CRM_BIRTHDAY_DAYS` dias. A tela mostra
     por segmento quantos podem receber e quantos estão bloqueados.
   - Campanha WhatsApp com mensagem modelo editável (`{nome}`,
     `{clinica}`; preço fechado com `R$` é recusado — guardrail),
     limite de envio com teto `CRM_CAMPAIGN_MAX` e registro por
     paciente (`recall_campaigns`/`recall_recipients`):
     enviado/simulado/bloqueado com motivo/falhou e depois
     respondeu/agendou/converteu, marcados automaticamente (resposta
     no WhatsApp, novo agendamento, orçamento aprovado, dentro de
     `CRM_RECALL_RESPONSE_DAYS`) ou corrigidos manualmente.
     Métrica de retorno: % resposta e % agendamento por campanha.
   - Nunca envia sem consentimento do paciente ou com opt-out da
     conversa (bloqueado com registro, nada sai). Sem credencial,
     registra como simulado. Na Cloud API fora da janela de 24h, só
     com template aprovado `WHATSAPP_TEMPLATE_RECALL`; sem ele,
     bloqueia com o motivo. QR continua só teste/uso interno.
3. **Lista de espera da agenda** (`/crm/lista-espera`)
   - Entrada com paciente, dentista opcional, procedimento, janela
     de datas, período preferido, prioridade e confirmação de que o
     paciente pediu contato para encaixe.
   - Cancelamento de consulta futura — na agenda **ou pelo
     WhatsApp** — sugere candidatos compatíveis (dentista, janela,
     período, procedimento; prioridade e tempo de espera ordenam) e
     oferece o horário por WhatsApp aos primeiros
     `CRM_WAITLIST_OFFER_LIMIT` (padrão 3), com expiração em
     `CRM_WAITLIST_OFFER_HOURS` (padrão 4h). Sem consentimento de
     encaixe/opt-out/fora da janela Cloud: oferta registrada como
     bloqueada, recepção confirma manualmente. Fluxo de cancelamento
     existente não muda para quem cancelou.
   - Resposta do paciente (**ACEITAR ENCAIXE**/**RECUSAR ENCAIXE**)
     ou confirmação manual da recepção: aceite cria agendamento
     confirmado, tira da lista e encerra as outras ofertas do
     horário (conflito de agenda é conferido; quem perde volta para
     a lista). Expiração preguiçosa ao abrir o CRM/responder, ou
     cron `python app.py crm-expirar-ofertas`. Oferta manual também
     existe (recepção oferece um horário específico).
4. **Auditoria/exportação/perfis**
   - Auditado: mover etapa, dados do orçamento, tarefa
     criar/concluir/cancelar, enviar campanha, corrigir destinatário,
     entrar/sair da lista, ofertar/aceitar/recusar/expirar encaixe e
     encaixe oferecido por cancelamento.
   - Exportação ganhou 6 CSVs (`crm_orcamento_etapas`, `crm_tarefas`,
     `crm_campanhas_recall`, `crm_campanha_destinatarios`,
     `crm_lista_espera`, `crm_ofertas_encaixe`) e colunas de funil em
     `orcamentos.csv`.
   - Perfis: recepção/admin operam o CRM inteiro; **dentista vê só o
     funil dos orçamentos vinculados a ele** (valores ele já via em
     Orçamentos; não move etapa, não vê campanha/lista de espera/
     tarefas dos outros; orçamento sem dentista não aparece para
     ele); financeiro não acessa CRM. Decisão documentada no README.
   - Variáveis novas em `.env.example`, `docker-compose.yml` e tabela
     do README; Dockerfile inalterado (nenhum módulo novo; templates
     novos entram por `templates/`).

### Self-tests (números)

- Novos: `tests/test_roadmap4_crm.py` com **18 testes** cobrindo
  mover etapa/motivo de perda obrigatório/sincronia com status
  legado/histórico, orçamento legado ganhando etapa na subida,
  tarefa atrasada/concluir/alerta no menu, conversão por
  período/dentista/origem, alerta de parado, os 5 segmentos com
  negativos (visita recente, já agendou, faltou e voltou), campanha
  simulada bloqueando sem consentimento e opt-out sem enviar nada,
  limite/teto e guardrail de preço, Cloud fora da janela sem/com
  template (transporte falso, nada de rede), respondeu→agendou→
  converteu de ponta a ponta (gateway QR falso), oferta por
  cancelamento na agenda e via WhatsApp, aceite pelo WhatsApp
  criando agendamento e saindo da lista, compatibilidade/
  prioridade da lista, expiração + aceite expirado não agenda +
  recusa/aceite manual, sem consentimento de encaixe bloqueia o
  envio, oportunidade do WhatsApp no funil, perfis 403
  (dentista/financeiro) e escopo do dentista, auditoria e os 6 CSVs
  novos da exportação.
- Suíte completa: **61 → 79 testes, todos passando**.
- Smoke HTTP via test client: **29/29 rotas** (críticas existentes:
  saúde, login, dashboard, pacientes, prontuário, agenda, orçamentos
  e detalhe, financeiro, estoque, WhatsApp, usuários, minha conta,
  auditoria, exportar, Pix, conciliação, NFS-e, assinaturas,
  convênios e sub-telas; novas: `/crm`, `/crm/funil`,
  `/crm/lista-espera`, `/crm/campanhas/<id>`).
- Servidor real (`python app.py`, SQLite temporário): `/saude` 200,
  `/login` 200, `/crm` sem login → 302 para login; comando
  `crm-expirar-ofertas` rodou (0 expiradas no banco de smoke).

### Bugs achados/corrigidos

- Nenhum bug pré-existente nos fluxos tocados: a suíte dos Blocos
  1–3 seguiu verde sem ajustes nos testes antigos (cancelamento,
  confirmação e triagem do WhatsApp intactos).
- Durante o bloco, um assert de teste esperava "bloqueadas" em
  minúsculas e a tela usa "Bloqueadas" — corrigido o teste, não a
  tela. Nenhum outro defeito apareceu nos self-tests.

### Decisões

- Etapas fixas em código (prazos/limites por env): etapa
  renomeável/criável quebraria conversão e histórico a cada ajuste;
  se a clínica quiser outra etapa, é mudança pequena e consciente.
- `status` legado e etapa sincronizados nos dois sentidos em vez de
  migrar todo mundo para a etapa: convênio/Pix/assinatura e telas
  antigas continuam valendo, inclusive `expirado` preservado.
- Segmento inclui quem está bloqueado (sem consentimento/opt-out) e
  a tela/campanha mostram o bloqueio com registro: esconder
  esconderia o tamanho do problema da base de consentimento.
- Campanha fora da janela de 24h da Cloud API sem template aprovado
  **não** tenta texto livre: bloqueia com motivo, igual ao espírito
  da confirmação de presença. Encaixe idem (sem template de encaixe
  neste bloco; recepção confirma manualmente).
- Oferta de encaixe vai para até 3 pacientes por padrão, por ordem
  de resposta (configurável até 1): horário de encaixe é perecível;
  quem perde volta para a lista automaticamente e tudo fica
  registrado. Consentimento do encaixe é específico (paciente pediu
  para ser chamado), separado do consentimento geral de contato, e
  opt-out barra sempre.
- Conversão do recall por janela de dias sobre o último envio
  (respondeu/agendou/converteu automáticos + correção manual): é
  métrica operacional honesta, não atribuição causal.
- Dentista só vê o próprio funil e não opera; financeiro fora do
  CRM. Recepção é quem opera funil/campanha/lista, como já opera
  agenda e WhatsApp.

### Limitações

- Sem campanha agendada/recorrente nem régua automática de
  follow-up: segmento é fotografia do envio, tarefa é manual e
  alerta é visual (menu/telas), sem e-mail/WhatsApp de aviso.
- Oportunidade do WhatsApp vira orçamento manualmente (origem
  WhatsApp na criação); não há conversão automática oportunidade →
  orçamento nem vínculo gravado além do `budget_id` já existente.
- Aniversário é só segmento de recall (mesma regra de
  consentimento); não há mensagem automática no dia.
- Lista de espera não considera duração maior que o horário aberto
  além da duração da consulta cancelada/oferta manual, nem sala/
  equipamento; conflito é só por dentista, como na agenda atual.
- Expiração de oferta é preguiçosa (abrir CRM/responder) ou por
  cron; sem cron, oferta vencida só expira no próximo acesso —
  mas aceite vencido nunca cria agendamento.
- Nada foi exercitado contra Cloud API/gateway reais neste bloco:
  simulado, transporte falso e gateway falso nos testes.

### Pendências de Guilherme

1. **Textos de campanha aprovados**: aprovar/ajustar o texto padrão
   de recall (e variantes por segmento, se quiser) e, quando a Cloud
   API estiver ativa, aprovar o template de recall na Meta e
   preencher `WHATSAPP_TEMPLATE_RECALL` no `.env` do servidor.
   Sem template, campanha fora da janela de 24h fica bloqueada.
2. **Prazos de recall/funil**: confirmar os padrões ou ajustar no
   `.env` — última visita (`CRM_RECALL_MONTHS=6`), orçamento parado
   (`CRM_STALE_BUDGET_DAYS=7`), falta recente (`CRM_NO_SHOW_DAYS=30`),
   aniversário (`CRM_BIRTHDAY_DAYS=7`), teto por campanha
   (`CRM_CAMPAIGN_MAX=50`), validade/limite da oferta de encaixe
   (`CRM_WAITLIST_OFFER_HOURS=4`, `CRM_WAITLIST_OFFER_LIMIT=3`).
3. **Base atual de consentimento**: conferir quantos pacientes têm
   consentimento de contato registrado (a tela `/crm` mostra os
   bloqueados por segmento) e registrar o consentimento de quem
   autorizar, no cadastro do paciente — sem isso o recall não sai
   para eles, de propósito. Idem confirmar, ao montar a lista de
   espera, o pedido de contato para encaixe de cada paciente.
4. **Dentista/origem nos orçamentos**: passar a preencher na criação
   (e corrigir os abertos na tela do orçamento) para conversão por
   dentista/origem e o funil do dentista fazerem sentido; orçamento
   sem dentista não aparece no funil de nenhum dentista.
5. Opcional: agendar o cron de expiração de ofertas no servidor
   (`docker compose exec app python app.py crm-expirar-ofertas`,
   ex. de hora em hora) — sem ele, a expiração acontece ao abrir o
   CRM ou quando o paciente responde.

## Bloco 5 — Clínico (2026-12-21)

### Achado inicial

- O prontuário era só anamnese + evoluções em texto livre: o campo
  "dente" da evolução aceitava qualquer texto ("36 oclusal") e não
  havia estado dentário estruturado nem onde guardar foto,
  radiografia ou PDF do paciente.
- Não existia nenhum upload de arquivo no sistema; o teto global de
  requisição era 5 MB (`MAX_CONTENT_LENGTH`), abaixo do padrão de
  20 MB pedido para anexos — sem ajustar isso, o Flask recusaria o
  upload com 413 antes da validação da rota.
- Pillow não está instalado nem em `requirements.txt`; pela regra de
  não adicionar dependência pesada, a miniatura precisava funcionar
  sem ele.
- O backup automatizado (`deploy/backup-db.sh`) cobre só o banco:
  anexo em arquivo fora do banco ficaria fora do backup se ninguém
  incluísse o volume — risco registrado como pendência abaixo.

### Implementado

**Odontograma visual** (`/pacientes/<id>/odontograma`, aba no
prontuário):

- Dentição permanente FDI 11–48 e decídua 51–85, alternável;
  desenho em SVG gerado no servidor (sem CDN), 5 faces por dente
  (V/L/M/D/O-I) com orientação correta por quadrante (vestibular
  cima/baixo conforme arcada, mesial voltada à linha média, centro
  incisal nos anteriores e oclusal nos posteriores). Clique na face
  seleciona/desmarca, clique no número seleciona o dente inteiro;
  sem JavaScript o formulário (seletor + caixas de face) funciona.
- 14 condições com cor e legenda: hígido, cárie, restauração,
  selante, fratura, endodontia, coroa, prótese, implante, ausente,
  extração indicada, resto radicular, incluso/impactado, outro.
  Ausente/extração indicada ganham X sobre o dente.
- Etapa do lançamento: condição atual, **planejado** (contorno
  tracejado, não altera o estado) ou **executado** (vira o estado);
  planejado/executado exigem texto do procedimento e podem vincular
  um orçamento **do próprio paciente** (orçamento de outro é
  recusado).
- Histórico é a fonte da verdade (tabela `odontogram_entries`): o
  estado atual por dente/face é derivado do lançamento vigente mais
  recente (dente inteiro pinta todas as faces; face posterior
  sobrescreve só ela). Correção = **anular com motivo** e relançar;
  histórico por dente mostra quem/quando/o quê, inclusive anulados.
- Impressão pelo navegador: cabeçalho (clínica/paciente/dentição/
  data), desenho com cores (`print-color-adjust`), legenda e
  histórico; formulário e navegação somem no papel.
- Evolução continua podendo referenciar dente (com sugestões FDI) e
  dente válido vira link para o histórico daquele dente.

**Anexos no prontuário** (aba/seção Anexos):

- Upload JPG/PNG/WebP/PDF/DICOM com validação de extensão **e**
  magic bytes (renomear executável não passa; DICOM exige preâmbulo
  `DICM` do padrão PS3.10), tamanho máximo `ATTACHMENT_MAX_MB`
  (padrão 20 MB; teto global do Flask ajustado para caber o anexo
  + margem, com página de erro 413 em pt-BR).
- Arquivo fora de `static/`, em `ATTACHMENTS_DIR` (Compose: volume
  novo `clinica_anexos` em `/app/dados/anexos`, criado no Dockerfile
  com o dono do usuário do app), nome armazenado aleatório
  (32 hex + extensão canônica), permissão 0600, SHA-256 e tamanho
  gravados. Nenhuma URL pública/adivinhável: abrir/baixar só pela
  rota autenticada, com `nosniff`, `Cache-Control: private,
  no-store` e conferência de que o anexo é daquele paciente (404
  cruzado). DICOM sempre baixa (navegador não exibe).
- Categoria (foto/radiografia/documento/exame/outro), descrição,
  dente FDI opcional e vínculo opcional a evolução do paciente
  ("anexar arquivo" na linha da evolução pré-seleciona).
- Miniatura: sem Pillow (padrão) a lista mostra o original reduzido
  por CSS; se o Pillow estiver instalado no ambiente, gera
  miniatura JPEG de até 320 px automaticamente, sem mudar código.
- **Exclusão lógica auditada**: some da lista/download, binário
  permanece no disco para recuperação; purga é manual no servidor.
- Exportação: `odontograma.csv` completo e `anexos_metadados.csv`
  só com metadados (sem binário, sem nome armazenado; SHA-256
  permite conferir a cópia do volume) + nota nos `metadados.json`.
  README ganhou seção "Clínico (Bloco 5)" com o passo a passo e o
  alerta de backup do volume junto ao banco, com comando de exemplo.

**Acesso e auditoria:** decisão restritiva — odontograma e anexos
só para **dentista/admin**, inclusive leitura; recepção/financeiro
recebem 403 em todas as rotas (GET, registrar, anular, upload,
download, excluir), igual ao prontuário. Auditados: visualizar/
registrar/anular odontograma e anexar/visualizar/baixar/excluir
anexo (miniatura da listagem não gera auditoria própria; a abertura
do prontuário já é auditada).

Sem dependência nova, sem tocar `site/` nem `whatsapp_gateway/`,
migração só por `create_all` das duas tabelas novas (nenhuma coluna
nova em tabela existente), idempotente em PostgreSQL/SQLite.

### Self-tests (números)

- Antes: **79 testes verdes**. Depois: **92 verdes** (79 + 13 novos
  em `tests/test_roadmap5_clinico.py`), suíte completa em ~57 s.
- Novos cobrem: estado derivado (face x dente inteiro, planejado
  não vira estado, anulado ignorado), layout de faces por
  quadrante, registrar condição/face com cor/legenda/histórico/
  auditoria, decídua 51–85 e FDI inválido recusado, planejado x
  executado (procedimento obrigatório, vínculo com orçamento do
  paciente e recusa de orçamento alheio), anulação revertendo o
  estado, magic bytes (válidos e falsos, DICOM sem preâmbulo),
  upload válido com hash/nome aleatório/download/headers, tipo
  falso e arquivo grande recusados sem gravar nada, PDF/DICOM e
  vínculo com evolução (alheia recusada), exclusão lógica (some da
  lista/download, binário fica, auditoria), 403 de recepção/
  financeiro em todas as rotas clínicas e dentista liberado,
  exportação com metadados e sem binário/nome armazenado.
- Smoke HTTP em servidor real (SQLite temporário): `/saude`, login,
  cadastro de paciente, odontograma permanente e decíduo, registro
  de cárie 36 O/V, prontuário com abas, upload multipart PNG,
  download com `nosniff`, rotas críticas (`/`, `/agenda`,
  `/pacientes`, `/orcamentos`, `/estoque`, `/exportar`) todas 200 e
  acesso anônimo ao anexo redirecionando para o login.
- Migração conferida sobre cópia do `clinica.db` local: tabelas
  novas criadas, dados existentes preservados; arquivo de anexo
  gravado com permissão 0600.

### Bugs achados/corrigidos

- Teto global de 5 MB recusaria anexo legítimo de até 20 MB com
  413 genérico: `MAX_CONTENT_LENGTH` agora deriva de
  `ATTACHMENT_MAX_MB` (+ margem de multipart) e o erro 413 volta
  para a tela de origem com mensagem em pt-BR.
- Nenhum bug de regressão: os 79 testes anteriores seguiram verdes
  sem alteração.

### Decisões

- **Histórico como fonte da verdade** (sem tabela de "estado
  atual"): estado derivado evita divergência entre desenho e
  histórico e torna anulação/correção naturais. Custo: derivar em
  memória por paciente — trivial na escala da clínica.
- **Acesso restritivo** (dentista/admin, sem leitura mínima para
  recepção/financeiro): odontograma e radiografia são dado clínico;
  se a recepção precisar anexar documento administrativo no futuro,
  é decisão nova (categoria separada), não afrouxar este bloco.
- **Sem Pillow**: miniatura por CSS com o original; Pillow, se um
  dia for instalado por outro motivo, ativa miniatura real sozinho.
- **DICOM opaco**: aceita e guarda o arquivo padrão, sem
  visualizador nem leitura de metadados; download para o software
  da clínica. DICOM sem preâmbulo `DICM` é recusado de propósito
  (validação por magic bytes).
- **Exclusão lógica sem purga automática**: prontuário não se apaga
  por clique; liberar disco é ato manual e consciente no servidor.
- Vínculo do planejado/executado é com o **orçamento** (não com item
  do orçamento): suficiente para rastrear; item exigiria seleção
  encadeada e o procedimento já vai em texto.

### Limitações

- Sem visualizador DICOM, edição/medida/contraste de radiografia,
  nem importação automática do sensor — upload é manual.
- Sem Pillow, foto grande pesa na abertura do prontuário (a
  "miniatura" é o original reduzido por CSS).
- Odontograma não gera orçamento a partir do planejado, não tem
  faces compostas pré-definidas (MOD etc.), raízes/canais, nem
  desenho anatômico de coroa/raiz — é o diagrama de faces clássico.
- Um arquivo por upload (sem múltiplos de uma vez nem arrastar).
- A purga de anexos excluídos e a conferência de integridade por
  SHA-256 são manuais; não há rotina de verificação do volume.

### Pendências de Guilherme

1. **Volume no servidor**: ao atualizar, o Compose cria o volume
   `clinica_anexos` sozinho (conferir o nome real com
   `docker volume ls`, há prefixo do projeto) — e o **backup
   precisa passar a copiar banco + volume de anexos juntos**
   (comando de exemplo no README). Incluir o volume no
   `deploy/backup-db.sh` automatizado ficou para decisão dele
   (mexe no script de backup já em uso); até lá, backup só do banco
   restaura metadados sem os arquivos.
2. **Sensor de raio-X/formato**: confirmar como o sensor/software da
   clínica exporta (DICOM padrão com `DICM`, JPG ou PNG) e testar
   um arquivo real de cada tipo; se sair DICOM cru sem preâmbulo ou
   formato proprietário, decidir exportar em JPG/PNG ou afrouxar a
   validação conscientemente.
3. **Limite de tamanho**: confirmar se 20 MB por arquivo basta
   (foto de celular e panorâmica costumam caber; tomografia/CBCT
   não é caso de uso aqui) ou ajustar `ATTACHMENT_MAX_MB` no `.env`.
4. Opcional: instalar Pillow na imagem para miniaturas reais se o
   prontuário ficar pesado com muitas fotos (mudança de
   `requirements.txt`/Dockerfile, não feita neste bloco).

## Bloco 6 — Preços, POPs, BI e IA assistiva (2026-12-21, final)

### Achado inicial

- Base: Blocos 1–5 entregues, **92 testes verdes** (conferido no
  início), `app.py` com 8.193 linhas. Não havia histórico de preços
  (só custo do lote), POPs viviam fora do sistema (13 fontes Markdown
  + 188 Word nas pastas `pop-*/`), relatórios eram o dashboard e os
  alertas de convênio/CRM no menu, e IA era só o ponto de extensão
  desligado do WhatsApp (`llm_reply`).
- As fontes Markdown já traziam checklists estruturados (`- [ ]` /
  `- ☐` em seção própria) e modelos em subseções — deu para indexar
  sem reescrever conteúdo: 63 checklists executáveis, 409 itens,
  66 modelos no texto e 66 Word listados, 259 marcações `[DECISÃO RT]`
  somadas nas 13 áreas.

### Implementado

**1. Pesquisa de preços ligada ao estoque QR** (`/precos`,
admin/financeiro):

- Tabelas `price_sources` e `price_observations`. Histórico por
  produto com origem (manual, **cotação de representante**, CSV,
  coleta de URL), preço+frete, fornecedor, data, validade e URL;
  **última compra** = lote mais recente com custo, média = todos os
  lotes (o QR/etiqueta continua sendo o lote).
- **Painel de oportunidades**: melhor preço fresco
  (`PRICE_OBSERVATION_MAX_AGE_DAYS`, padrão 90, validade respeitada)
  pelo menos `PRICE_OPPORTUNITY_THRESHOLD_PERCENT` (padrão 10%)
  abaixo da última compra, com queda % vs última e vs média,
  economia/unidade e saldo/mínimo; **aproveitada/ignorada** (e
  reabrir) tira do painel. **Estoque mínimo com melhor preço
  conhecido** na tela de Estoque e no BI.
- **Importação CSV** `produto;preco;fornecedor;data;url;frete;validade`
  (nome exato ou id; linha errada é listada e não entra).
- **Coleta automática desligada por padrão e por fonte**: fonte
  cadastrada (URL + regex simples grupo 1, ou primeiro "R$ …") só
  coleta **ativa + termos confirmados** na tela; timeout
  (`PRICE_COLLECT_TIMEOUT`), erro registrado na fonte, URL
  local/privada recusada (SSRF básico), observação gravada com
  auditoria. Lote pelo cron: `python app.py precos-coletar`.
  Respeito a termos é decisão registrada da clínica, não presumida.

**2. POPs/checklists embutidos** (`/pops`):

- `scripts/importar_pops.py <pasta-fonte>` copia os 13
  `protocolos-*-pop.md` para `repo/pops/<area>.md` e gera
  `pops/indice.json` com os nomes dos Word (modelos/checklists) —
  **sem .docx no repo/imagem**; Dockerfile faz `COPY pops ./pops`.
  `POPS_DIR` permite apontar outra pasta.
- Biblioteca indexada (seções, checklists, modelos, contagem de
  `[DECISÃO RT]`), busca por texto, leitura completa renderizada no
  servidor (Markdown→HTML mínimo com escape total, sem CDN).
  **Status "minuta aguardando validação/assinatura do RT" visível**
  na biblioteca, na área, no checklist e no registro do prontuário.
- **Checklist executável** (`pop_checklist_runs/items`): iniciar da
  área com paciente/atendimento opcionais (atendimento de outro
  paciente é recusado), itens marcáveis com quem/quando e observação
  por item, responsável editável, concluir (pendência exige
  justificativa) ou cancelar. Com paciente, só **dentista/admin**
  conclui e vira **evolução no prontuário** + auditoria; rotina sem
  paciente a recepção conclui. Leitura dos POPs: todos os perfis.

**3. BI/alertas acionáveis** (`/bi`):

- Faltas/no-show 90 dias com taxa, orçamentos parados, conversão do
  funil por etapa, ocupação da agenda 7/30 dias (minutos ÷ 8h/dia
  útil/dentista, aproximação declarada), recall devido.
- Admin/financeiro: glosas a vencer/vencidas, autorizações vencendo,
  estoque mínimo com melhor preço, lotes vencendo (`BI_EXPIRY_DAYS`),
  oportunidades de preço e **fluxo de caixa 30/60/90** (recebido,
  a receber de aprovados menos recebimentos vinculados, convênio
  pendente das guias pronta/enviada/parcial/glosada).
- Cada alerta com **link de ação**. **Dentista vê só o seu**
  (atendimentos/orçamentos/pacientes dele; sem financeiro, convênio
  nem estoque); recepção recebe 403.

**4. IA assistiva com revisão humana** (`/ia`):

- Tabela `ai_drafts`: rascunho de **evolução** das notas digitadas,
  **resumo de conversa WhatsApp** e **triagem sugerida** (botões na
  conversa). **Aprovação humana obrigatória** com edição do texto
  final e confirmação de revisão; sem isso nada é aplicado.
  Evolução aprovada vira evolução; triagem aprovada atualiza a
  demanda (categoria/prioridade/resumo parseados das linhas);
  resumo aprovado só fica registrado. **Nunca envia mensagem nem
  diagnostica.** Aviso visível em todas as telas.
- Provedor por env (`AI_PROVIDER/API_URL/API_KEY/MODEL/TIMEOUT`),
  cliente genérico **OpenAI-compatível** (`POST /chat/completions`)
  reusando `provider_http_json`. **Desligada sem chave** com mensagem
  clara e **fallback de modelo local** (template que estrutura as
  notas / regras de intenção existentes na triagem). Uso auditado
  sem gravar a chave (banco, auditoria, tela e exportação conferidos
  em teste). Rascunho é do autor (admin vê todos); financeiro 403.

**Auditoria/exportação**: auditados registrar/importar/coletar preço,
status de oportunidade, fonte ativar/desativar, visualizar POP,
iniciar/salvar/concluir/cancelar checklist, visualizar BI e
gerar/aprovar/rejeitar rascunho de IA. Exportação ganhou
`precos_fontes.csv`, `precos_observacoes.csv`, `pop_checklists.csv`,
`pop_checklist_itens.csv` e `ia_rascunhos.csv`. Menu ganhou
Preços/POPs/BI/IA assistiva por perfil. Sem dependência nova, sem
tocar `site/` nem `whatsapp_gateway/`, migração só por `create_all`
das 5 tabelas novas (idempotente; conferida sobre cópia do
`clinica.db` local). README ganhou a seção do Bloco 6 (ativação,
termos de coleta, LGPD da IA), `.env.example`/`docker-compose.yml`
com as variáveis novas.

### Self-tests (números)

- Antes: **92 testes verdes**. Depois: **108 verdes** (92 + 16 novos
  em `tests/test_roadmap6_final.py`), suíte completa em ~68 s.
- Novos cobrem: cotação de representante virando oportunidade
  (-20% vs última compra, limiar respeitado abaixo dele),
  aproveitada/ignorada, melhor preço no alerta de mínimo do estoque,
  CSV com linha errada recusada, fonte desligada não coleta (sem
  rede), ativar sem termos recusado, coleta mockada gravando
  observação e falha registrando erro, extrator de preço e recusa
  SSRF, biblioteca POP 13 áreas indexada (checklists/modelos/RT),
  busca e minuta visível, checklist vinculado gerando evolução no
  prontuário, conclusão parcial sem justificativa recusada, recepção
  não conclui com paciente, BI admin (faltas, parado, glosa, fluxo
  30/60/90 com valores conferidos, mínimo/validade, conversão,
  ocupação, recall), BI dentista só o seu e recepção 403 em
  BI/Preços, IA desligada com template e aprovação sem revisão
  recusada, IA ligada com mock HTTP (payload/modelo conferidos,
  chave ausente de banco/auditoria/tela), resumo que não envia nada,
  triagem que só vira demanda após aprovação, rejeição sem efeito,
  financeiro 403 na IA e rascunho alheio 403, exportação com os 5
  CSVs novos e sem chave.
- Smoke HTTP em servidor real (SQLite temporário): `/saude`, login,
  `/`, `/agenda`, `/pacientes`, `/orcamentos`, `/estoque`, `/precos`,
  `/pops`, `/pops/urgencias`, `/bi`, `/ia`, `/whatsapp`,
  `/financeiro`, `/exportar` todos 200; fluxo produto→lote→cotação
  mostrando "Oportunidades de compra (1)" e checklist de rotina
  criado pela tela.

### Bugs achados/corrigidos

- Template do POP quebrava com `checklist.items` (colisão com o
  método `dict.items` do Jinja): chave renomeada para `itens` no
  parser/rotas/template — pego no smoke antes dos testes.
- Radiologia lista os modelos como seções `## … MOD-RAD-01` (sem
  seção "Modelos"): parser passou a reconhecer `MOD-XX-NN` no título
  da seção; todas as 13 áreas agora listam modelos.
- Nenhum bug de regressão: os 92 testes anteriores seguiram verdes
  sem alteração.

### Decisões

- **Coleta web opt-in por fonte com termos confirmados**, não um
  crawler genérico: o risco jurídico/operacional (termos do site,
  apresentação diferente, preço de vitrine ≠ preço negociado) fica
  com registro manual/CSV/representante como caminho principal e a
  coleta como exceção consciente. Regex simples em vez de seletor
  CSS/JS: sem dependência nova e previsível; site dinâmico continua
  manual.
- **POP embutido é a minuta, marcada como minuta**: embutir não
  aprova. Checklist concluído registra execução (e no prontuário),
  mas a vigência continua dependendo da assinatura do RT.
- **BI operacional, sem inventar vencimento**: "a receber" é total
  aberto de aprovados (não há parcelas/vencimento cadastrados) e
  ocupação é aproximação declarada — número honesto vale mais que
  precisão falsa.
- **IA só rascunha**: a barreira é a aprovação humana com edição e
  confirmação; fallback local existe para o fluxo não depender de
  contratar provedor, mas é template — não finge resumir.
- Preços/POPs/BI/IA em tabelas novas sem coluna em tabela existente:
  atualização é só `create_all`, reversível ignorando as telas.

### Limitações

- Extrator de preço simples (regex/primeiro "R$"): JavaScript, login,
  captcha, preço por quantidade/apresentação e frete do site não são
  tratados; marca/apresentação equivalentes são conferência humana.
- Sem agendamento interno de coleta (cron externo chama
  `precos-coletar`), sem alerta push de oportunidade (painel/BI).
- POPs: modelos Word só listados (não editáveis no sistema), busca é
  substring sem ranking, renderização Markdown é mínima (tabelas
  simples, sem imagem/âncora fina).
- BI sem contas a pagar, DRE, metas ou série histórica exportável
  além dos CSVs existentes; recall do dentista é aproximação pelos
  pacientes que ele atendeu.
- IA: qualidade depende do provedor/modelo; prompt restritivo não
  garante ausência de invenção — revisão humana é obrigatória por
  desenho. Conteúdo enviado ao provedor sai da clínica (LGPD).

### Pendências de Guilherme

1. **Fontes de preço reais**: cadastrar produtos com marca/
   apresentação e preço da última compra (lotes), representantes e
   sites usados; decidir, fonte a fonte, se os termos permitem
   coleta automática antes de ativar qualquer uma — e agendar o
   `precos-coletar` no cron do servidor se ativar. Limiar de
   oportunidade (10%) e validade da observação (90 dias) são
   ajustáveis no `.env`.
2. **Chave de IA (opcional)**: escolher provedor OpenAI-compatível,
   avaliar contrato/LGPD para dado de paciente, preencher
   `AI_PROVIDER/API_URL/API_KEY/MODEL` só no `.env` do servidor e
   testar com caso fictício antes de uso real. Sem isso, segue o
   template local.
3. **Validação RT dos POPs** (pendência que atravessa o roadmap):
   responsável técnico revisa as 13 áreas, fecha as `[DECISÃO RT]`,
   assina a versão 1.0 e define vigência/treinamento; depois rodar
   `scripts/importar_pops.py` com a fonte revisada e atualizar a
   imagem. Até lá, tudo segue marcado como minuta.
4. Pendências herdadas dos blocos anteriores que este bloco não
   fecha: Meta/Cloud API e QR do WhatsApp, backup do volume de
   anexos no script automatizado, credenciais de provedores
   Pix/NFS-e/assinatura/convênio e decisões clínicas/fiscais
   registradas nos Blocos 1–5.

## Fechamento do roadmap (Blocos 1–6)

O roadmap aprovado em 2026-12-20 foi executado na íntegra, na ordem
recomendada pela pesquisa de estado da arte, com self-test a cada
bloco e este registro de achados:

| Bloco | Entrega | Testes |
|---|---|---|
| 1 Segurança/base | backup externo testado, 2FA TOTP, auditoria com tela, exportação completa | 25 → 34 |
| 2 Dinheiro/documento | Pix, conciliação OFX/CSV, NFS-e, assinatura/aceite | 34 → 48 |
| 3 Convênio sem glosa evitável | operadoras/tabelas, elegibilidade, autorização, guias TISS, glosas/recursos | 48 → 61 |
| 4 CRM | funil de orçamentos, recall consentido, lista de espera | 61 → 79 |
| 5 Clínico | odontograma visual FDI, anexos do prontuário | 79 → 92 |
| 6 Preços/POPs/BI/IA | pesquisa de preços no estoque QR, POPs/checklists embutidos, BI/alertas, IA assistiva com revisão humana | 92 → 108 |

Princípios mantidos nos 6 blocos: núcleo próprio onde a Loddi ganha
do SaaS genérico e integração comprada/configurável no commodity
regulado (tudo que depende de contratação/credencial ficou
implementado e pronto para ativar por `.env`, desligado sem chave);
migrações leves idempotentes sem Alembic; pt-BR; auditoria e
exportação acompanhando cada entidade nova; nenhum segredo no repo;
`site/` e `whatsapp_gateway/` intocados pelos blocos do roadmap.

O que **não** está fechado é o que depende de decisão/contratação/
validação fora do código — consolidado nas pendências de cada bloco,
com destaque para: configuração Meta/Cloud API do WhatsApp,
credenciais dos provedores (Pix/NFS-e/assinatura/convênio/IA),
backup automatizado do volume de anexos, fontes de preço reais e a
validação/assinatura dos POPs pelo responsável técnico. Com essas
ativações, o sistema cobre o escopo do roadmap; evoluções futuras
(Instagram/captação, prescrição/atestado, contas a pagar/parcelas,
app do paciente) são escopo novo, não dívida deste roadmap.

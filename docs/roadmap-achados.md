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

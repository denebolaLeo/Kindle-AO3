---
title: Kindle-AO3 Translator
emoji: 📖
colorFrom: red
colorTo: gray
sdk: docker
app_port: 7860
pinned: false
---

# Kindle-AO3 Translator

Aplicação web com visual inspirado no Archive of Our Own (AO3) para baixar fanfics diretamente de links do AO3 ou traduzir arquivos `.epub`, `.pdf` e `.html` para Português (PT-BR), com download em **EPUB** (pronto para Kindle) ou **PDF**.

## Recursos

- **Link direto do AO3** ou **Upload de `.epub`, `.pdf` e `.html`** (compatível com o `Download -> HTML` do AO3).
- **Download em EPUB ou PDF**: escolha o formato desejado ou baixe ambos após a tradução.
- **Motores de Tradução**:
  - **Google Translate (Gratuito)**: rotação multi-canal sem necessidade de chave.
  - **Google Gemini AI (Literário)**: suporta chaves do Google AI Studio (`AIza...`) e Vertex AI Express (`AQ....`), configuráveis pela tela ou via variável `GEMINI_API_KEY` / `.env`.
- **Visual AO3 Clássico & Reversi (Escuro)** + **Modo Bilíngue opcional**.

## Rodar Localmente

```bash
./run.sh
```

Ou:

```bash
python3 app.py
```

Acesse `http://127.0.0.1:8080` (ou pelo celular na mesma rede Wi-Fi usando o IP local do computador).

## Como Subir Grátis na Nuvem (Para Usar no Celular de Qualquer Lugar)

### Opção 1: Hugging Face Spaces (Grátis, sem cartão)
1. Crie uma conta em [huggingface.co](https://huggingface.co) e clique em **New Space**.
2. Escolha **Space SDK: Docker** -> **Blank** (plano **Free**).
3. Envie os arquivos deste projeto (nunca envie o arquivo `.env`!).
4. Em **Settings -> Variables and secrets**, adicione um **New secret** com nome `GEMINI_API_KEY` e cole a sua chave.
5. Em 1–2 minutos seu site estará no ar com link HTTPS para usar no celular.

### Opção 2: Render.com (Grátis)
1. Suba o projeto para um repositório no GitHub (o `.gitignore` já protege o `.env`).
2. No [render.com](https://render.com), crie um **New -> Blueprint** (ou **Web Service** com Docker usando o `render.yaml` incluso).
3. Nas variáveis de ambiente (`Environment`), adicione `GEMINI_API_KEY` com sua chave.

## Testes

```bash
python3 tests/test_pipeline.py
```

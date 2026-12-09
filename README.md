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


## Testes

```bash
python3 tests/test_pipeline.py
```

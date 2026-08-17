# GTI Links Monitor

Monitor de disponibilidade de links e APIs com alerta visual e sonoro. Python 3.10+, Windows. Licença MIT, publicado no GitHub.

Contexto completo: `Documentos\Obsidian Vault\Projetos\GTI Links Monitor.md`

## Restrições do projeto

- **Única dependência externa é `requests`.** O resto é stdlib (`tkinter`, `winsound`, `winreg`). Gráficos são desenhados nativamente — **não introduza matplotlib**, isso economiza ~40 MB no `.exe`.
- **O programa inteiro vive em `gti_links_monitor.py`**, arquivo único. Foi escolha, não descuido.

## O princípio: não gritar à toa

Exige **N falhas seguidas** antes do alarme. O estado INSTÁVEL existe justamente para que oscilação de rede não vire sirene.

Os dois níveis são **deliberadamente desiguais**: se o amarelo fosse tão intrusivo quanto o vermelho, os dois seriam ignorados.

- 🔴 pisca a **~2,2 Hz — abaixo do limite de 3 Hz das diretrizes de fotossensibilidade**. Não aumente.
- 🟡 banner + toque único. Não pisca, não repete.

## Robustez que já foi paga — não regrida

- **O alarme nunca fica mudo**: som do monitor → som padrão → **bipe embutido**. Arquivo ausente ou corrompido cai para o bipe e avisa qual falhou.
- **`monitores.json` ilegível não trava o programa**: preserva `.invalido`, avisa e abre vazio. Aceita com ou sem BOM.
- **`historico.jsonl` é uma linha por evento**, à prova de corrupção.
- O início com o Windows é `HKCU` (**sem admin**) e **conserta sozinho o caminho** se a pasta mudar.

```bash
python gti_links_monitor.py
```

```bash
python build.py
```

Limitação declarada: **não notifica remotamente**. O projeto `TelegramComunication` (Telegram Gateway) é a peça que resolveria isso.

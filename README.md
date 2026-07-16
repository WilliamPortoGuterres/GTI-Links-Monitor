# GTI Links Monitor

**Monitor de disponibilidade de links e APIs, com alerta visual e sonoro, para Windows.**

[![Download](https://img.shields.io/badge/download-.exe%20(15%20MB)-3d7eff?style=flat-square)](https://github.com/WilliamPortoGuterres/GTI-Links-Monitor/releases/latest)
[![Licença](https://img.shields.io/badge/licen%C3%A7a-MIT-22c55e?style=flat-square)](LICENSE)
![Python](https://img.shields.io/badge/python-3.10%2B-3d7eff?style=flat-square)
![Dependências](https://img.shields.io/badge/depend%C3%AAncias-apenas%20requests-8592ad?style=flat-square)

Feito para ficar aberto num canto da tela da equipe de TI. Quando um link ou API cai, a tela pisca em vermelho, o alarme toca e o nome do serviço afetado aparece na hora.

## Destaques

- **Não grita à toa** — exige N falhas seguidas antes de disparar o alarme. Uma oscilação isolada da rede aparece em amarelo, sem sirene.
- **Dois níveis de gravidade** — 🔴 vermelho (queda confirmada) pisca e toca em repetição; 🟡 amarelo (lento ou instável) só informa, com um toque único.
- **APIs autenticadas** — headers customizados, corpo de requisição e SSL opcional para certificados internos autoassinados.
- **Alarme que nunca fica mudo** — som próprio por monitor (WAV/MP3), e se o arquivo sumir, o bipe embutido assume e avisa.
- **Histórico em disco** — quedas, recuperações e lentidões com causa e duração, exportáveis em CSV.
- **Página de métricas** — gráficos de uptime, latência no tempo e incidentes, desenhados nativamente (sem matplotlib).
- **Reconhecimento estilo plantão** — silencia o incidente atual, mas rearma sozinho se outro serviço cair.
- **Modo compacto automático** — cabe em um quarto da tela, com encaixe nos quatro cantos.
- **Autônomo** — inicia com o Windows e já começa a monitorar, sem ninguém clicar em nada.

## Como executar

### Executável (recomendado — não precisa de Python)

Baixe o `.exe` na [página de Releases](https://github.com/WilliamPortoGuterres/GTI-Links-Monitor/releases/latest), coloque em qualquer pasta e dê dois cliques. Sem instalação, sem Python, sem dependências.

### A partir do código

```
python -m pip install requests
python gti_links_monitor.py
```

Requer Python 3.10+ no Windows. A única dependência externa é a `requests`; o resto é biblioteca padrão (tkinter, winsound, winreg).

## Gerar o .exe

```
python build.py
```

O executável sai em `dist/` com cerca de 15 MB, ícone próprio e sem janela de console. O build já exclui bibliotecas pesadas desnecessárias — os gráficos são desenhados nativamente, sem matplotlib, o que economiza uns 40 MB.

## Arquivos gerados

| Arquivo | Conteúdo |
|---|---|
| `monitores.json` | Cadastro dos monitores, configurações e estatísticas de uptime |
| `historico.jsonl` | Log de incidentes (uma linha por evento, à prova de corrupção) |

Ambos são criados **ao lado do executável** na primeira execução. Para levar tudo para outra máquina, copie o `.exe` e o `monitores.json` juntos.

Se o `monitores.json` estiver ilegível (JSON quebrado por uma edição manual, por exemplo), o programa **não trava**: preserva uma cópia como `monitores.json.invalido`, avisa na barra de status e abre com a lista vazia. Editar o arquivo no Bloco de Notas é seguro — ele aceita o arquivo com ou sem BOM.

## Duas páginas

| Aba | O que traz |
|---|---|
| **Monitores** | Painel operacional: cards de estado, alertas, ações |
| **Métricas** | Visão analítica: gráficos, comparativo entre os links, exportação CSV |

A aba Métricas mostra uptime por monitor, latência ao longo do tempo (com as falhas marcadas em X vermelho), latência média comparada, incidentes por monitor e uma tabela com mínima/máxima/média. Ela se atualiza sozinha a cada 5 segundos enquanto estiver aberta — fechada, não gasta processamento à toa.

> Os gráficos de latência cobrem **a sessão atual** (as amostras ficam em memória). Uptime, incidentes e histórico são acumulados de todas as execuções, pois ficam em disco.

## Rodando em um canto da tela

Feito para ficar aberto num canto de um monitor. Em **⚙ Configurações → Janela** há botões que encaixam o programa em um quarto da tela, em qualquer um dos quatro cantos, além das opções de manter sempre visível sobre outras janelas e lembrar a posição ao reabrir.

A interface entra em **modo compacto sozinha** quando a janela fica pequena: as fontes diminuem, os botões viram ícones, as URLs somem dos cards e os seis indicadores refluem para duas ou três linhas. Nada é cortado — a janela funciona até 360x300.

## Deixar rodando sem intervenção

Em **⚙ Configurações → Janela**, duas opções que se completam:

| Opção | Efeito |
|---|---|
| **Iniciar junto com o Windows** | O programa abre sozinho no logon |
| **Iniciar o monitoramento automaticamente ao abrir** | Já começa a monitorar (ligado por padrão) |

Com as duas ligadas: liga o computador e ele já está monitorando, sem ninguém clicar em nada.

O início com o Windows é registrado apenas para **o seu usuário** (`HKCU\...\Run`), então **não exige administrador** e não afeta outras contas da máquina. Se você mover o programa de pasta, ele detecta e conserta o caminho registrado sozinho na próxima abertura — sem isso, o Windows tentaria abrir um arquivo inexistente a cada logon, em silêncio.

Para desligar, é só desmarcar a opção (ou remover a entrada pelo Gerenciador de Tarefas → aba Inicializar).

> Rodando pelo código-fonte em vez do `.exe`, a opção registra o `pythonw.exe` mais o caminho do script. Funciona, mas o `.exe` é mais simples de manter — sobretudo se a pasta mudar de lugar.

## Estados de um monitor

| Estado | Significado | Alerta |
|---|---|---|
| **ONLINE** | Respondendo dentro do esperado | — |
| **LENTO** | Respondeu certo, mas acima do limite de tempo configurado | 🟡 Amarelo |
| **INSTÁVEL** | Falhou, mas ainda não atingiu o número de falhas para confirmar | 🟡 Amarelo |
| **OFFLINE** | Queda confirmada | 🔴 Vermelho |
| **PAUSADO** | Monitor desativado manualmente | — |

O estado **INSTÁVEL** é o que evita alarme falso: uma oscilação isolada da rede aparece em amarelo, mas só vira sirene se persistir.

## Os dois níveis de alerta

Os níveis são deliberadamente diferentes em intensidade. Se o amarelo fosse tão intrusivo quanto o vermelho, a distinção perderia o sentido e os dois passariam a ser ignorados.

### 🔴 Vermelho — queda confirmada

Tela piscando em vermelho (a ~2,2 Hz, abaixo do limite de 3 Hz das diretrizes de fotossensibilidade), som em repetição até resolver, banner com os nomes dos links fora do ar e o ícone piscando na barra de tarefas — este último funciona mesmo com a janela minimizada.

- **Reconhecer alarme** — silencia o incidente atual mantendo-o visível na tela. Se **outro** monitor cair depois, o alarme rearma sozinho.
- **Alarme: ON/OFF** — silencia tudo permanentemente até ser religado.

### 🟡 Amarelo — link lento ou instável

Banner amarelo fixo com o nome e a latência medida, contador **ATENÇÃO** no painel e um **toque único** — a tela **não pisca** e o som **não fica repetindo**.

- **Dispensar aviso** — esconde o banner; o card continua amarelo. Um monitor **diferente** entrando em lentidão reexibe o banner.

Tudo no amarelo é configurável em **⚙ Configurações → Alerta amarelo**:

| Opção | O que faz |
|---|---|
| **Ativar o alerta amarelo** | Desligado, links lentos seguem marcados no card, mas sem banner, som ou contador |
| **Mostrar banner amarelo** | Desliga só o banner, mantendo som e contador |
| **Tratar instável como amarelo** | Se desligado, só a lentidão gera amarelo |
| **Tocar som ao entrar em amarelo** | Independente do alarme vermelho |
| **Limite de lentidão padrão** | Vale para monitores novos; há um botão para aplicar a todos de uma vez |
| **Intervalo mínimo entre toques** | Impede que um link oscilante vire uma sequência de toques (padrão 60s) |

Cada monitor ainda pode ter seu próprio limite de lentidão, na aba *Avançado* do cadastro — um portal interno e uma API externa raramente têm a mesma expectativa de tempo.

Quando os dois níveis estão ativos, o vermelho aparece sempre acima do amarelo. Dispensar o aviso amarelo de um monitor **não** silencia o alarme caso ele venha a cair de fato.

Se a máquina não tiver áudio disponível (comum em sessões de acesso remoto), uma faixa avisa no topo que o som não vai tocar. Os alertas visuais continuam funcionando.

## Som do alarme

O botão **♪ Som** no cabeçalho configura os dois níveis: o **alarme vermelho** (repetido) e o **aviso amarelo** (toque único, que pode ser desligado).

O som do vermelho funciona em três camadas, do mais específico para o mais geral:

1. **Som do monitor** — definido na aba *Avançado* de cada monitor. Útil para dar um som mais agressivo aos serviços críticos e distinguir de ouvido qual caiu.
2. **Som padrão** — vale para todo monitor que não tenha som próprio.
3. **Bipe embutido** — usado quando não há nenhum arquivo configurado. Não depende de arquivo nenhum.

Formatos aceitos: **WAV, MP3, WMA e MIDI**. Os botões **Testar** deixam você ouvir antes de salvar, e **Limpar** volta ao nível de cima (o som do monitor volta a usar o padrão; o padrão volta ao bipe embutido).

Se o arquivo escolhido for apagado, movido ou estiver corrompido, o **bipe embutido assume automaticamente** e uma faixa amarela avisa qual arquivo falhou. O alarme nunca fica mudo por causa de um arquivo ausente.

Quando vários monitores estão fora ao mesmo tempo, toca o som do primeiro ainda não reconhecido. Ao reconhecer esse, o alarme rearma com o som do próximo.

> Os arquivos de som são referenciados por caminho, não copiados. Se levar o `monitores.json` para outra máquina, os sons precisam existir no mesmo caminho lá — caso contrário o bipe embutido assume.

## Monitorando APIs autenticadas

Na aba **Avançado** do cadastro:

- **Headers** — um por linha, no formato `Nome: valor`. Linhas iniciadas por `#` são comentários.
  ```
  Authorization: Bearer eyJhbGciOiJIUzI1NiIs...
  X-Api-Key: abc123
  ```
- **Corpo da requisição** — enviado em POST, PUT e PATCH.
- **Validar certificado SSL** — desmarque para servidores internos com certificado autoassinado.

> O `monitores.json` é um arquivo de texto comum. Se você guardar tokens nele, proteja a pasta de acordo — o programa não criptografa esse conteúdo.

## Ajuste fino (aba Avançado)

- **Falhas p/ confirmar queda** (padrão 2) — quantas falhas seguidas antes do alarme. Aumente em redes instáveis; use 1 para serviços críticos onde cada segundo conta.
- **Espera entre tentativas** (padrão 5s) — intervalo curto usado na recheagem enquanto confirma a suspeita, em vez de esperar o intervalo cheio.
- **Marcar LENTO acima de** (padrão 2000ms) — limite de degradação de desempenho.

## Verificação de conteúdo

O campo **Texto esperado** confere se a resposta contém uma string específica — útil para APIs que devolvem HTTP 200 com erro no corpo. Não funciona com o método HEAD, que não retorna corpo; o programa avisa se você tentar essa combinação.

## Histórico

O botão **Histórico** abre a lista de eventos, com data, hora, causa e duração, e permite exportar tudo em CSV (compatível com Excel). São registrados quatro tipos:

| Evento | Quando |
|---|---|
| **QUEDA** | Link saiu do ar (confirmado) |
| **RECUPERAÇÃO** | Voltou, com a duração total da queda |
| **LENTIDÃO** | Passou do limite de tempo, com a latência medida |
| **NORMALIZADO** | Voltou à velocidade normal |

## Limitações conhecidas

Vale saber antes de depender do programa:

- **Roda em uma máquina só.** Se o computador desligar, o monitoramento para e ninguém é avisado. Monitoramento crítico de verdade exige um segundo ponto de observação.
- **Não notifica remotamente.** Sem e-mail, Telegram ou WhatsApp — o alarme só alcança quem estiver perto da máquina.
- **Só Windows.** O alarme sonoro usa `winsound`/MCI e o início automático usa o registro do Windows.
- **Tokens em texto puro.** Os headers ficam no `monitores.json` sem criptografia; proteja a pasta conforme a necessidade.
- **Gráficos de latência cobrem a sessão atual.** Uptime, incidentes e histórico persistem entre execuções; as amostras de latência ficam em memória.

## Estrutura

| Arquivo | Papel |
|---|---|
| `gti_links_monitor.py` | O programa inteiro, em arquivo único |
| `build.py` | Gera o `.exe` com PyInstaller |
| `criar_icone.py` | Gera o `icone.ico` sem depender de bibliotecas externas |

## Licença

[MIT](LICENSE) — use, modifique e distribua à vontade, inclusive comercialmente.

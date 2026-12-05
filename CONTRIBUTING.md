# Contribuir com o Animus

Criado e mantido por Guilherme Pinheiro, no ecossistema Datano.

Abra uma issue com uma reprodução mínima antes de propor mudanças extensas.
Envie pull requests focados, com descrição do problema, alteração e validação.
Execute os testes relevantes com `python -m pytest tests/<arquivo>` em um
ambiente isolado. Não use dados reais, colete históricos nem conecte um hub
pessoal ou corporativo para testar uma contribuição.

Para a suíte completa, use `python scripts/ci/validate.py` no ambiente de
desenvolvimento preparado. O executor isola perfis, dados de provedores e
fixtures; no Windows, verifica ACLs reais nos testes nativos. Skips de plataforma
e de privilégio para symlinks são explícitos. Consulte
[a qualificação Windows](docs/WINDOWS-SUITE-VALIDATION.md).

## Estrutura do repositório

- [`animus/`](animus/) contém o código Python do Hub, dos peers e do MCP.
- [`desktop/`](desktop/) contém o aplicativo Windows e suas dependências de build.
- [`scripts/`](scripts/) contém automação de instalação, compilação e validação.
- [`tests/`](tests/) contém os testes Python e os testes nativos do Windows.
- [`skills/`](skills/) contém as skills distribuídas com o projeto.
- [`vps-hub/`](vps-hub/) contém a integração de implantação no VPS Hub.
- [`docs/`](docs/) contém guias e evidências, incluindo o [relatório de testes da versão 0.1.0](docs/evidence/test-report-0.1.0.md).

O empacotamento usa `build/` e `dist/` como diretórios de saída. Caches locais
do Python, pytest e Ruff também ficam fora do Git. Antes de limpar uma saída
de release, confira se o artefato publicado tem o mesmo SHA-256. Guarde
evidências locais de homologação e estado de peers fora dessas saídas.

Novas contribuições devem ser de sua autoria ou ter origem e licença
compatíveis documentadas. Elas são recebidas sob AGPL-3.0-only, preservando
os direitos dos respectivos autores; contribuir não transfere copyright.
Preserve atribuições e identifique alterações conforme a licença.
Consulte LICENSE, NOTICE e TRADEMARKS.md.

Nunca inclua segredos, arquivos `.env`, bancos de memórias, transcrições,
configurações de peers, logs reais ou dados de clientes. Use exemplos
sintéticos. Vulnerabilidades e credenciais expostas seguem SECURITY.md.

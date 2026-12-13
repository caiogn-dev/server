# Scripts antigos de hot-deploy (um por feature) — aposentados em 12/12/2026

Cada um copiava do working tree uma lista de arquivos escrita à mão. Isso deixou
o 1b2c9a9d subir pela metade (sacola_da_casa.py sim, tasks.py não), e o cartão da
sacola da casa ficou quebrando sem ninguém ver.

Agora é um só: `bash scripts/deploy_server2.sh` (plano) · `--testar` · `--subir`.
Ele compara os containers com o git e sobe, do commit, tudo o que falta.
Ficam aqui só como histórico do que cada deploy levou.

# VPS alma ve geri alma

Sunucu: `/root/tokenoskobi` (git deposu). Servisler: `tokenoskobi` (panel), `tokenoskobi-executor`, `-watcher`, `-analyzer`, `-news`, `tokenoskobi-sellability-audit` (zamanlayıcı).

## Alma
1. PR `main`'e birleşti ve testler yeşil.
2. `cd /root/tokenoskobi && git status --short` temiz olmalı. Temiz değilse dur, nedenini bul.
3. `git pull --ff-only`.
4. Yalnızca değişen servisi yeniden başlat (örn. `systemctl restart tokenoskobi-executor`). Alım yapan executor'ı yeniden başlatmadan önce açık işlem (OPEN, SELLING, BUYING) olup olmadığına bak.
5. `systemctl is-active <servis>` ve `journalctl -u <servis> -n 30 --no-pager` ile doğrula.
6. Panel: https://panel.tokenoskobi.site/ açılıyor mu.

## Geri alma
1. `git log --oneline -5` ile önceki sağlam commit'i bul.
2. `main` üzerinde `git revert <commit>` ile PR aç (geçmiş silinmez), birleştir, yukarıdaki alma adımlarını uygula.
3. Acil durumda: canlıyı kapat (`rm /root/.local/state/tokenoskobi/executor/ENABLED` ya da yürütücünün kullandığı `ENABLED` yolu) ve sonra düzelt.

## Senkron kontrolü
- Yerel `main` ile VPS aynı commit'te olmalı: `git rev-parse HEAD` her ikisinde de aynı.
- VPS'te izlenmeyen/değişmiş dosya olmamalı: `git status --short` boş.

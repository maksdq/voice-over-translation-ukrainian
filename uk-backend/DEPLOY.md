# Деплой `uk-backend` на Oracle Cloud Always Free (1 GB RAM)

## 1. Додати 2 GB swap (щоб не було OOM і не заважати Telegram-ботам)
```bash
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

## 2. Встановити Docker (якщо ще немає)
```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER
# перелогінься або виконай: newgrp docker
```

## 3. Клонувати репозиторій і налаштувати `.env`
```bash
git clone https://github.com/maksdq/voice-over-translation-ukrainian.git
cd voice-over-translation-ukrainian/uk-backend
cp .env.example .env
nano .env
```
Вкажи:
```env
DEEPL_API_KEY=твій_ключ_deepl
VOT_DOMAIN=vot.твій-домен.com
```

## 4. DNS і порти
- У панелі домену (або Cloudflare) додай **A-запис**: `vot.твій-домен.com` → IP твого Oracle-сервера.
  *(Якщо використовуєш Cloudflare, для Caddy найкраще ставити Proxy = **DNS only** під час першого отримання сертифікату, або SSL mode **Full (strict)**).*
- В **Oracle Cloud Security List** і firewall сервера відкрий порти **`80`** та **`443`**:
```bash
sudo iptables -I INPUT -p tcp --dport 80 -j ACCEPT
sudo iptables -I INPUT -p tcp --dport 443 -j ACCEPT
```

## 5. Запуск
```bash
docker compose up -d --build
```
Перевірка:
```bash
curl https://vot.твій-домен.com/health
# очікується: {"ok": true, "voices": ["ostap", "polina"]}
```

## 6. Корисні команди
```bash
# логи
docker compose logs -f vot-uk

# оновити після змін у git
git pull && docker compose up -d --build

# розмір кешу
du -sh cache/
```

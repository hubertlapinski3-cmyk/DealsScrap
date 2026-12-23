# Installer le bot sur ton ordinateur Linux

Pour un Linux où rien n'est encore installé. Il faut environ 15 minutes, 3 Go libres et une connexion internet.

Fonctionne sur Ubuntu, Linux Mint, Debian et Raspberry Pi OS 64 bits. Le script connaît aussi Fedora, Arch et openSUSE.
Pour voir ton système : `cat /etc/os-release`.

## 1. Prépare le token (téléphone)

1. Dans Telegram, ouvre **@BotFather**.
2. Pas encore de bot : envoie `/newbot` et suis les questions. Bot existant : envoie `/token` et choisis-le.
3. Garde la conversation ouverte. Le token ressemble à `123456789:AAH...`.

Le token est le mot de passe du bot. S'il a été montré quelque part, envoie `/revoke` à @BotFather pour en recevoir un nouveau.
Pour le copier facilement, ouvre https://web.telegram.org sur l'ordinateur Linux.

## 2. Installe (ordinateur Linux)

Ouvre l'application **Terminal** (souvent Ctrl+Alt+T). Copie chaque ligne, colle-la avec **Ctrl+Maj+V**, puis Entrée.

```bash
sudo apt update && sudo apt install -y git
```

```bash
git clone https://github.com/hubertlapinski3-cmyk/DealsScrap.git ~/DealsScrap
```

```bash
cd ~/DealsScrap && ./install.sh
```

La première ligne demande ton mot de passe Linux. Rien ne s'affiche pendant que tu le tapes, c'est normal.
Sur Fedora, remplace la première ligne par `sudo dnf install -y git`.

## 3. Réponds au script

Le script installe tout seul le reste, puis demande deux choses :

1. **Le token** : colle-le (Ctrl+Maj+V), puis Entrée. Rien ne s'affiche, c'est normal.
2. **Un code** : il affiche 6 chiffres. Dans Telegram, ouvre ton bot, appuie sur **Démarrer** et envoie-lui ces chiffres.
   Le bot ne répondra ensuite qu'à toi.

Un message « Bot connecté » arrive dans Telegram, puis le terminal affiche « Terminé ».

## 4. C'est fini

Le bot cherche sur 2ememain environ 5 fois par jour et t'envoie les nouveaux bons deals. Il redémarre tout seul avec
l'ordinateur. Celui-ci doit rester allumé : désactive la mise en veille dans ses réglages.

| Dans Telegram | Effet |
|---|---|
| `/deals` | les meilleurs deals du moment |
| `/cherche` | chercher maintenant |
| `/pause` et `/resume` | arrêter et reprendre la recherche |
| `/status` | vérifier que tout va bien |
| une capture d'écran Facebook | année, note et message pour le vendeur |

Les conditions de 2ememain interdisent l'extraction répétée de ses annonces ; `/pause` arrête la recherche.

## Commandes utiles

| Dans le terminal | Effet |
|---|---|
| `cd ~/DealsScrap && git pull && ./install.sh` | mettre à jour (Entrée pour garder le token) |
| `cd ~/DealsScrap && ./install.sh` | changer de token |
| `sudo systemctl status dealsscrap` | voir si le bot tourne (`q` pour quitter) |
| `journalctl -u dealsscrap -n 50` | lire les derniers messages du bot |
| `sudo systemctl disable --now dealsscrap` | arrêter le bot pour de bon |

## Problèmes

| Message | Solution |
|---|---|
| `sudo: command not found` ou `is not in the sudoers file` | Tape `su -`, donne le mot de passe root, puis `apt install -y sudo && /usr/sbin/usermod -aG sudo TON_NOM` avec ton nom d'utilisateur Linux. Redémarre et recommence l'étape 2. |
| `destination path ... already exists` | Le dossier existe déjà : passe à la ligne suivante. |
| `Could not get lock` | Une mise à jour du système est en cours. Attends quelques minutes et recommence. |
| `Telegram refuse ce token` | Un `/revoke` a créé un token plus récent : copie le dernier. |
| `Le bot tourne déjà ailleurs` | Le même token est utilisé sur un autre appareil : arrête cet autre bot. |
| Le script s'arrête | Relance `./install.sh`, il reprend sans rien perdre. |

Pour demander de l'aide, copie les dernières lignes du terminal, jamais le token ni le fichier `.env`.

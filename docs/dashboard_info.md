# Configurazione Dashboard Streamlit su Oracle Cloud (OCI)

Guida completa per abilitare l'accesso remoto alle dashboard Streamlit (porta **8501** per HYPE e porta **8502** per SOL) su istanze Compute di Oracle Cloud Infrastructure (OCI).

---

## Panoramica delle Porte

- **Porta 8501**: Dashboard Streamlit per il bot **HYPE** (`hype.txt`)
- **Porta 8502**: Dashboard Streamlit per il bot **SOL** (`hyper_sol.txt`)

Per visualizzare le dashboard via browser all'indirizzo `http://<IP_PUBBLICO_ORACLE>:8501` e `http://<IP_PUBBLICO_ORACLE>:8502`, il traffico deve essere autorizzato su **due livelli**:
1. Nel **pannello web di OCI** (Security List della VCN).
2. Nel **firewall interno del sistema operativo** della macchina virtuale.

---

## 1. Configurazione nel Pannello Web di Oracle OCI (Security List)

1. Accedi alla [Console Oracle Cloud](https://cloud.oracle.com/).
2. Dal menu di navigazione principale (in alto a sinistra): **Networking** $\rightarrow$ **Virtual Cloud Networks (VCN)**.
3. Seleziona la tua VCN attiva, quindi clicca sulla tua **Public Subnet**.
4. Nella colonna a sinistra clicca su **Security Lists** e seleziona la **Default Security List for...**.
5. Clicca su **Add Ingress Rules** e compila il modulo come segue:

| Campo | Valore Consigliato | Note |
| :--- | :--- | :--- |
| **Source Type** | `CIDR` | Standard |
| **Source CIDR** | `0.0.0.0/0` | Aperto a tutti (oppure `TUO_IP_PUBBLICO/32` per massima sicurezza) |
| **IP Protocol** | `TCP` | Protocollo HTTP/WebSockets di Streamlit |
| **Source Port Range** | *(Lascia vuoto / All)* | Qualsiasi porta sorgente |
| **Destination Port Range** | `8501-8502` *(o `8502`)* | Apre simultaneamente entrambe le dashboard |
| **Description** | `Streamlit Dashboards HYPE e SOL` | Descrizione per promemoria |

6. Clicca su **Add Ingress Rules** per salvare.

---

## 2. Configurazione del Firewall Interno della VM (via SSH)

Le immagini Linux fornite da Oracle OCI includono un firewall di default che blocca tutte le connessioni in ingresso tranne la porta SSH 22.

Collegati in SSH alla tua istanza ed esegui i comandi relativi alla tua distribuzione:

### Opzione A: Se utilizzi **Ubuntu** (OCI Standard con `iptables`)

```bash
# Apri le porte 8501 e 8502 nella catena INPUT di iptables
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8501 -j ACCEPT
sudo iptables -I INPUT 6 -m state --state NEW -p tcp --dport 8502 -j ACCEPT

# Salva le regole per mantenerle attive anche dopo un riavvio della VM
sudo netfilter-persistent save
```

*(Se sulla tua VM hai invece abilitato `ufw`, esegui: `sudo ufw allow 8501/tcp && sudo ufw allow 8502/tcp`)*

### Opzione B: Se utilizzi **Oracle Linux** (con `firewalld`)

```bash
# Aggiungi le porte alla zona pubblica permanente
sudo firewall-cmd --permanent --add-port=8501/tcp
sudo firewall-cmd --permanent --add-port=8502/tcp

# Ricarica il firewall per applicare i cambiamenti
sudo firewall-cmd --reload
```

---

## 3. Avvio delle Dashboard Streamlit

Di default Streamlit ascolta solo su `localhost` (`127.0.0.1`), rendendolo irraggiungibile dall'esterno. È **fondamentale** aggiungere il parametro `--server.address 0.0.0.0`.

### Avvio in Primo Piano (Test)

- **Dashboard HYPE (porta 8501):**
  ```bash
  streamlit run dashboard.py --server.port 8501 --server.address 0.0.0.0 -- --file hype.txt
  ```

- **Dashboard SOL (porta 8502):**
  ```bash
  streamlit run dashboard.py --server.port 8502 --server.address 0.0.0.0 -- --file hyper_sol.txt
  ```

---

## 4. Esecuzione Persistente in Background (Produzione)

Per evitare che le dashboard si chiudano quando ti disconnetti da SSH, puoi avviarle in background con `nohup`:

```bash
# Avvio Dashboard HYPE in background
nohup streamlit run dashboard.py --server.port 8501 --server.address 0.0.0.0 -- --file hype.txt > dashboard_hype.log 2>&1 &

# Avvio Dashboard SOL in background
nohup streamlit run dashboard.py --server.port 8502 --server.address 0.0.0.0 -- --file hyper_sol.txt > dashboard_sol.log 2>&1 &
```

Per verificare che siano regolarmente in esecuzione:
```bash
ps aux | grep streamlit
```

Per terminare una dashboard in background:
```bash
pkill -f "streamlit run dashboard.py"
```

---

## 5. Risoluzione Problemi Comuni (Troubleshooting)

1. **La pagina non carica / Timeout del browser:**
   - Verifica che Streamlit stia ascoltando su `0.0.0.0` e non su `127.0.0.1`:
     ```bash
     ss -tuln | grep -E "8501|8502"
     ```
     L'output deve mostrare `0.0.0.0:8501` e `0.0.0.0:8502`.
   - Verifica che la porta risponda localmente sulla macchina:
     ```bash
     curl -I http://localhost:8502
     ```
2. **Errore "Connection refused":**
   - Assicurati che lo script Streamlit non sia crashato leggendo il log:
     ```bash
     cat dashboard_sol.log
     ```


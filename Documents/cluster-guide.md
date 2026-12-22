<div align="center">
  <h1>🌐 Guía de Clúster Multi-Mapa y Multi-Servidor / Cluster Guide</h1>
  <p>
    <b>Select Language / Selecciona Idioma:</b><br>
    <a href="#-español"><b>🇪🇸 Español</b></a> &nbsp;|&nbsp; <a href="#-english"><b>🇬🇧 English</b></a>
  </p>
</div>

---

<details open>
<summary><h2 id="-español" style="display:inline-block;">🇪🇸 Español (Haz clic aquí para contraer / desplegar)</h2></summary>

### 🌐 Cómo funciona un clúster en ARK

ARK **no** enlaza los mapas por API web ni conectando paneles entre sí. Los enlaza mediante **dos requisitos idénticos** en todos los nodos:

1. El mismo **`CLUSTER_ID`** (por ejemplo `MiGranCluster`).
2. Una **carpeta `/clusters` compartida** (`ClusterDirOverride=/home/steam/clusters`), donde ARK almacena los supervivientes, dinosaurios y objetos subidos a los obeliscos.

> [!NOTE]
> A partir de la **v2.3.0**, el panel inicia **vacío (0 mapas)**. Puedes crear el mapa que prefieras con **Nuevo Mapa** y eliminar cualquier nodo detenido.

---

### Opción 1: Varios mapas en el mismo servidor (desde el Panel Web)

Es la forma más rápida:
1. Abre **Servidores** en el panel web (`http://TU_IP:8080`).
2. Pulsa **+ Nuevo Mapa**.
3. Elige el mapa oficial (ej. *The Island*, *Scorched Earth*, *Ragnarok*, *Fjordur*), nombre y límites de jugadores.
4. El panel asigna automáticamente:
   - Puertos libres sin colisión (`server_port`, `query_port`, `rcon_port`).
   - Carpeta de guardado aislada (`AltSaveDir`).
   - El mismo `CLUSTER_ID` y `/home/steam/clusters` compartido.
5. Asegúrate de tener abiertos los rangos de puertos en `docker-compose.yml`:
   - `7777-7800/udp` (Juego)
   - `27015-27035/udp` (Query Steam)
   - `27020-27035/tcp` (RCON, opcional si no usas clientes externos)

---

### Opción 2: Varios contenedores Docker en la misma máquina

Si prefieres un contenedor independiente por mapa, usa [`docker-compose.cluster.yml`](../docker-compose.cluster.yml):
1. Ambos servicios deben compartir el mismo `CLUSTER_ID` (ej. `MiGranCluster`).
2. Ambos deben montar el mismo volumen compartido:
   ```yaml
   volumes:
     - cluster_data:/home/steam/clusters
   ```
3. Asigna puertos externos distintos para cada contenedor (ej. `7777/27015/27020` para el primero y `7779/27016/27021` para el segundo).
4. Levanta el stack:
   ```bash
   docker compose -f docker-compose.cluster.yml up -d
   ```

---

### Opción 3: Clúster en otro VPS / máquina física distinta

Para conectar un servidor principal en la **Máquina A** con otro mapa en la **Máquina B**:

1. **Mismo `CLUSTER_ID`:** configura exactamente el mismo valor en ambos `.env` / `docker-compose.yml` (ej. `CLUSTER_ID=MiGranCluster`).
2. **Compartir `/clusters` por red (NFS o SMB/Samba):**
   - **En la Máquina A (principal):** exporta la carpeta `./clusters` por **NFS** (recomendado en Linux por menor latencia) o **SMB/Samba**.
     Ejemplo de exportación NFS (`/etc/exports`):
     ```text
     /ruta/a/clusters IP_MAQUINA_B(rw,sync,no_subtree_check,no_root_squash)
     ```
     Luego ejecuta `sudo exportfs -ra`.
   - **En la Máquina B (secundaria):** monta esa carpeta compartida en local (por ejemplo en `/mnt/ark_clusters`):
     ```bash
     sudo mount -t nfs IP_MAQUINA_A:/ruta/a/clusters /mnt/ark_clusters
     ```
     *(Agrégalo a `/etc/fstab` para que se monte automáticamente al reiniciar).*
   - En el `docker-compose.yml` de la **Máquina B**, monta esa ruta en `/home/steam/clusters`:
     ```yaml
     volumes:
       - /mnt/ark_clusters:/home/steam/clusters
     ```
3. **Puertos públicos y firewall:** abre los puertos UDP de juego (`SERVER_PORT` y `SERVER_PORT + 1`) y query (`QUERY_PORT`) en el firewall/router de **ambas** máquinas para que los clientes puedan reconectar al viajar entre mapas.
4. **Paneles independientes:** cada máquina gestiona su propio panel web (`http://IP_A:8080` y `http://IP_B:8080`), pero los jugadores podrán transferir personajes, dinosaurios y objetos por los obeliscos entre ambas máquinas sin inconvenientes.

> [!TIP]
> **Dimensionamiento de RAM:** cada mapa adicional carga su propio proceso `ShooterGameServer` en memoria (escala de forma lineal aunque no haya jugadores conectados). Si usas el mismo host, verifica el consumo con `docker stats`.

---

### Explorador de Obeliscos

Desde la pestaña **Servidores → Explorador de Datos en Obeliscos (`/clusters`)** puedes ver qué supervivientes, dinos o tributos están actualmente en tránsito en la nube compartida y eliminar archivos huérfanos o corruptos si fuera necesario.

</details>

---

<details>
<summary><h2 id="-english" style="display:inline-block;">🇬🇧 English (Click here to expand / collapse)</h2></summary>

### 🌐 How ARK Clustering Works

ARK does **not** link maps over a web API or between web panels. It links them using **two identical settings** across every server node:

1. The same **`CLUSTER_ID`** (e.g. `MiGranCluster`).
2. A **shared `/clusters` directory** (`ClusterDirOverride=/home/steam/clusters`), where ARK stores uploaded survivors, dinosaurs, and items in obelisks.

> [!NOTE]
> Starting in **v2.3.0**, the panel starts **empty (0 maps)**. Create whichever map you want via **New Map** and delete any stopped node at any time.

---

### Option 1: Multiple Maps on the Same Host (via Web Panel)

1. Open **Servers** in the web panel (`http://YOUR_IP:8080`).
2. Click **+ New Map**.
3. Pick an official map (e.g. *The Island*, *Scorched Earth*, *Ragnarok*, *Fjordur*), name, and player cap.
4. The panel automatically assigns collision-free ports, isolated `AltSaveDir`, the same `CLUSTER_ID`, and the shared `/home/steam/clusters` path.
5. Make sure port ranges are published in `docker-compose.yml`:
   - `7777-7800/udp` (Game)
   - `27015-27035/udp` (Steam Query)
   - `27020-27035/tcp` (RCON, optional if not using external tools)

---

### Option 2: Multiple Docker Containers on the Same Host

Use [`docker-compose.cluster.yml`](../docker-compose.cluster.yml):
1. Set the exact same `CLUSTER_ID` on all services.
2. Mount the same shared Docker volume `cluster_data:/home/steam/clusters` in all services.
3. Map distinct host ports for each container (`7777/27015/27020`, `7779/27016/27021`, etc.).
4. Run `docker compose -f docker-compose.cluster.yml up -d`.

---

### Option 3: Connecting a Node on Another VPS / Physical Server

1. Set the exact same **`CLUSTER_ID`** on both **Host A** and **Host B**.
2. Share `./clusters` over the network using **NFS** (recommended on Linux) or **SMB/Samba** and mount it as `/home/steam/clusters` in both containers.
3. Forward/open the Game UDP (`SERVER_PORT` and `SERVER_PORT + 1`) and Query UDP (`QUERY_PORT`) ports on **both** machines.
4. Each machine keeps its own independent web panel (`http://IP_A:8080` and `http://IP_B:8080`), while players seamlessly transfer survivors, dinos, and items via obelisks between both servers.

</details>

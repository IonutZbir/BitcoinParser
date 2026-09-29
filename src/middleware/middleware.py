import json
import math
from flask import Flask, abort, jsonify, request
import requests

app = Flask(__name__)

# Configurazione di connessione locale al nodo Bitcoin Testnet
RPC_USER = "ionut"
RPC_PASSWORD = "ionut"
RPCTESTNET_URL = "http://127.0.0.1:18332/"


def btc_rpc_call(method, params=None, timeout=15):
    """Funzione helper con timeout parametrizzato."""
    if params is None:
        params = []

    payload = {
        "method": method,
        "params": params,
        "jsonrpc": "1.0",
        "id": "wallet_middleware",
    }
    headers = {"content-type": "application/json"}

    try:
        response = requests.post(
            RPCTESTNET_URL,
            data=json.dumps(payload),
            headers=headers,
            auth=(RPC_USER, RPC_PASSWORD),
            timeout=timeout,  # Usa il valore passato come argomento
        )
        return response.json()
    except requests.exceptions.RequestException as e:
        return {
            "result": None,
            "error": {"code": -1, "message": f"Connessione al nodo fallita: {str(e)}"},
        }
    except Exception as e:
        return {
            "result": None,
            "error": {"code": -2, "message": f"Errore generico RPC: {str(e)}"},
        }


def btc_to_sat_per_vb(btc_per_kvb: float) -> int:
    """Converte da BTC/kvB a sat/vB arrotondando per eccesso."""
    if not btc_per_kvb or btc_per_kvb <= 0:
        return 1
    # 1 BTC = 100_000_000 sat, 1 kvB = 1000 vB -> fattore 100_000
    sat_vb = math.ceil(btc_per_kvb * 100_000)
    return max(1, sat_vb)


def btc_to_sat(btc_val: float) -> int:
    """Converte un valore BTC in satoshi interi."""
    return round(btc_val * 100_000_000)


def get_target_fee(blocks: int, default: int = 1) -> int:
    """Esegue estimatesmartfee per un target di blocchi e converte in sat/vB."""
    try:
        res = btc_rpc_call("estimatesmartfee", [blocks, "CONSERVATIVE"])
        if res and res.get("result") and "feerate" in res["result"]:
            return btc_to_sat_per_vb(res["result"]["feerate"])
    except Exception:
        pass
    return default


# --- ENDPOINT DEL WALLET ---


@app.route("/api/network", methods=["GET"])
def get_network_info():
    """Ritorna lo stato di sincronizzazione del nodo."""
    rpc_res = btc_rpc_call("getblockchaininfo")

    if rpc_res.get("error") is None and rpc_res.get("result"):
        data = rpc_res["result"]
        safe_data = {
            "blocks": data.get("blocks"),
            "headers": data.get("headers"),
            "verificationprogress": data.get("verificationprogress"),
        }
        return jsonify({"status": "success", "data": safe_data})

    return jsonify(rpc_res), 500


def fetch_prevout(prev_txid: str, prev_vout: int):
    """Recupera i dettagli dell'output speso interrogando la transazione genitore."""
    try:
        parent_res = btc_rpc_call("getrawtransaction", [prev_txid, True])
        if parent_res and parent_res.get("result"):
            parent_tx = parent_res["result"]
            for out in parent_tx.get("vout", []):
                if out.get("n") == prev_vout:
                    spk = out.get("scriptPubKey", {})
                    # In Bitcoin Core v22+ 'address' è stringa singola, prima era 'addresses' (lista)
                    address = spk.get("address")
                    if not address and "addresses" in spk and spk["addresses"]:
                        address = spk["addresses"][0]

                    return {
                        "scriptpubkey": spk.get("hex", ""),
                        "scriptpubkey_asm": spk.get("asm", ""),
                        "scriptpubkey_type": spk.get("type", ""),
                        "scriptpubkey_address": address,
                        "value": btc_to_sat(out.get("value", 0.0)),
                    }
    except Exception:
        pass
    return None


@app.route("/api/tx/<txid>", methods=["GET"])
def get_transaction(txid):
    """Ritorna la transazione formattata secondo le specifiche dell'API di mempool.space."""
    rpc_res = btc_rpc_call("getrawtransaction", [txid, True])

    if rpc_res.get("error") or not rpc_res.get("result"):
        return (
            jsonify({"error": f"Transazione {txid} non trovata o nodo non pronto"}),
            404,
        )

    raw_tx = rpc_res["result"]

    # 1. Parsing degli Output (vout)
    formatted_vout = []
    total_out_sat = 0

    for out in raw_tx.get("vout", []):
        sat_val = btc_to_sat(out.get("value", 0.0))
        total_out_sat += sat_val

        spk = out.get("scriptPubKey", {})
        address = spk.get("address")
        if not address and "addresses" in spk and spk["addresses"]:
            address = spk["addresses"][0]

        formatted_vout.append({
            "scriptpubkey": spk.get("hex", ""),
            "scriptpubkey_asm": spk.get("asm", ""),
            "scriptpubkey_type": spk.get("type", ""),
            "scriptpubkey_address": address,
            "value": sat_val,
        })

    # 2. Parsing degli Input (vin) e calcolo valore totale input
    formatted_vin = []
    total_in_sat = 0
    is_coinbase = False

    for inp in raw_tx.get("vin", []):
        if "coinbase" in inp:
            is_coinbase = True
            formatted_vin.append({
                "is_coinbase": True,
                "sequence": inp.get("sequence", 0xFFFFFFFF),
                "scriptsig": inp.get("coinbase", ""),
                "scriptsig_asm": "",
                "witness": inp.get("txinwitness", []),
                "prevout": None,
            })
            continue

        prev_txid = inp.get("txid")
        prev_vout = inp.get("vout")
        scriptsig_data = inp.get("scriptSig", {})

        # Recupera il prevout per completare l'input in stile Mempool
        prevout_obj = fetch_prevout(prev_txid, prev_vout)
        if prevout_obj:
            total_in_sat += prevout_obj.get("value", 0)

        formatted_vin.append({
            "txid": prev_txid,
            "vout": prev_vout,
            "prevout": prevout_obj,
            "scriptsig": scriptsig_data.get("hex", ""),
            "scriptsig_asm": scriptsig_data.get("asm", ""),
            "witness": inp.get("txinwitness", []),
            "is_coinbase": False,
            "sequence": inp.get("sequence", 0xFFFFFFFF),
        })

    # 3. Calcolo Fee
    fee_sat = 0 if is_coinbase else max(0, total_in_sat - total_out_sat)

    # 4. Costruzione dello stato di conferma
    block_hash = raw_tx.get("blockhash")
    is_confirmed = block_hash is not None
    block_height = None
    block_time = raw_tx.get("blocktime") or raw_tx.get("time")

    if is_confirmed:
        # Se il campo blockheight non è direttamente in raw_tx, lo recuperiamo dall'header
        try:
            header_res = btc_rpc_call("getblockheader", [block_hash])
            if header_res and header_res.get("result"):
                block_height = header_res["result"].get("height")
                if not block_time:
                    block_time = header_res["result"].get("time")
        except Exception:
            pass

    status_obj = {
        "confirmed": is_confirmed,
        "block_height": block_height,
        "block_hash": block_hash,
        "block_time": block_time,
    }

    # 5. Assemblaggio payload Mempool compatibile
    mempool_payload = {
        "txid": raw_tx.get("txid"),
        "version": raw_tx.get("version"),
        "locktime": raw_tx.get("locktime"),
        "vin": formatted_vin,
        "vout": formatted_vout,
        "size": raw_tx.get("size"),
        "weight": raw_tx.get("weight"),
        "fee": fee_sat,
        "status": status_obj,
    }

    return jsonify(mempool_payload)


@app.route("/api/fees/recommended", methods=["GET"])
def get_fees_recommended():
    """Ritorna le fee consigliate con la stessa struttura dell'API di mempool.space."""
    min_fee = 1
    try:
        mempool_res = btc_rpc_call("getmempoolinfo")
        if (
            mempool_res.get("result")
            and "mempoolminfee" in mempool_res["result"]
        ):
            min_fee = btc_to_sat_per_vb(mempool_res["result"]["mempoolminfee"])
    except Exception:
        min_fee = 1

    fastest = get_target_fee(1, default=min_fee)
    half_hour = get_target_fee(3, default=min_fee)
    hour = get_target_fee(6, default=min_fee)
    economy = get_target_fee(144, default=min_fee)

    # Assicura monotonicità (fastest >= halfHour >= hour >= economy >= minFee)
    hour = max(hour, min_fee)
    half_hour = max(half_hour, hour)
    fastest = max(fastest, half_hour)
    economy = min(economy, hour)
    economy = max(economy, min_fee)

    return jsonify({
        "fastestFee": fastest,
        "halfHourFee": half_hour,
        "hourFee": hour,
        "economyFee": economy,
        "minimumFee": min_fee,
    })


@app.route("/api/address/<address>/utxo", methods=["GET"])
def get_address_utxos(address):
    """
    Ritorna le UTXO non spese per un dato indirizzo,
    con la stessa struttura JSON dell'API di mempool.space.
    """
    descriptor = f"addr({address})"

    rpc_res = btc_rpc_call("scantxoutset", ["start", [descriptor]], timeout=180)

    if rpc_res.get("error"):
        return (
            jsonify({"error": rpc_res["error"]["message"]}),
            500,
        )

    scan_res = rpc_res.get("result")
    if not scan_res or not scan_res.get("success", False):
        return (
            jsonify({"error": "Scansione UTXO fallita o chainstate non pronto"}),
            500,
        )

    utxos = scan_res.get("unspents", [])
    result = []

    for item in utxos:
        txid = item.get("txid")
        vout = item.get("vout")
        amount_btc = item.get("amount", 0.0)
        height = item.get("height")

        block_hash = None
        block_time = None
        if height and height > 0:
            try:
                hash_res = btc_rpc_call("getblockhash", [height])
                block_hash = hash_res.get("result")
                if block_hash:
                    header_res = btc_rpc_call("getblockheader", [block_hash])
                    header = header_res.get("result")
                    if header:
                        block_time = header.get("time")
            except Exception:
                pass

        utxo_entry = {
            "txid": txid,
            "vout": vout,
            "status": {
                "confirmed": True,
                "block_height": height,
                "block_hash": block_hash,
                "block_time": block_time,
            },
            "value": btc_to_sat(amount_btc),
        }
        result.append(utxo_entry)

    return jsonify(result)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000)

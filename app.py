import paramiko
from prometheus_client import start_http_server, Gauge
import re
import logging
import json
import time

from f5_exporter import settings
from f5_exporter import enums


logging.basicConfig(
    level=settings.LOGLEVEL,
    format='%(asctime)s - %(levelname)s - %(message)s'
)

connections = {}

node_current_connections_gauge = Gauge(
  'f5_current_connections', 
  'Current connections per node', 
  settings.node_info_labels)
node_max_connections_gauge = Gauge(
  'f5_max_connections', 
  'Current connections per node', 
  settings.node_info_labels)
node_bits_in_gauge = Gauge(
  'f5_bits_in', 
  'Inbound traffic per node', 
  settings.node_info_labels)
node_bits_out_gauge = Gauge(
  'f5_bits_out', 
  'Outbounf traffic per node', 
  settings.node_info_labels)
node_balancing_state_gauge = Gauge(
  'f5_balancing_state', 
  'Balancing state metric. 0 - Offline, 1 - StandBy, 2 - Online, 3 - Out Of Balance by monitor, 4 - Forced Down', 
  settings.node_info_labels)

def get_ssh_client(host):
    """Returns an active SSH client or create new in case if old is closed"""
    client = connections.get(host)
    
    # Check for client existance and whether connection is alive
    is_active = client and client.get_transport() and client.get_transport().is_active()

    if not is_active:
        if client:
            logging.info(f"Connection lost to {host}. Attempting to reconnect...")
        else:
            logging.info(f"Establishing initial connection to {host}...")
            
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        try:
            client.connect(
                hostname=host,
                username=settings.F5_USER,
                password=settings.F5_PASS,
                port=settings.F5_PORT,
                timeout=10,
                look_for_keys=False
            )
            connections[host] = client
            logging.info(f"Successfully connected to {host}")
        except Exception as e:
            logging.error(f"Failed to connect to {host}: {e}")
            return None
    return client

def prepare_json(data: str) -> str:
  data_str = data.decode('utf-8')
  data_str = re.sub(r'ltm pool ([\d\w\-_:.]+)\s{', '\"POOL-\\1\": {', data_str)
  data_str = re.sub(r'ltm node ([\d\w\-_:.]+)\s{', '\"\\1\": {', data_str)
  data_str = re.sub(r'\s\s\s(members)\s{', '\"\\1\": {', data_str)
  data_str = re.sub(r'\s\s\s([\d\w\-_,]+):([\d\w]+)\s{', '\"\\1:\\2\": {', data_str)
  data_str = re.sub(r'\s\s\s([\d\w\-_,]+)\s([\d\w\-_\.:,\(\);@\/ ]+)\s+}', '\"\\1\": \"\\2\"}', data_str)
  data_str = re.sub(r'\s\s\s([\d\w\-_\.]+)\ ([\d\w\-_\.:,\(\);@\/ ]+)', '\"\\1\": \"\\2\",', data_str)
  data_str = re.sub(r'}\s+\"', '},\n   \"', data_str)
  data_str = re.sub(r'\%\d{3}', '', data_str)
  data_str = re.sub(r'^([\w\W\s\S\d\D]+)$', '{\\1}', data_str)
  return data_str

def get_balancer_status(host) -> dict:
    client = get_ssh_client(host)
    if not client:
        return None

    try:
        stdin, stdout, stderr = client.exec_command('show ltm pool members field-fmt raw', timeout=15)
        data = stdout.read() + stderr.read()
        if not data:
            return None
        data_json = prepare_json(data)
        return dict(json.loads(data_json))
    except Exception as e:
        logging.error(f"Error executing command on {host}: {e}")
        # При ошибке закрываем клиент, чтобы на следующей итерации создался новый
        if host in connections:
            connections[host].close()
            del connections[host]
        return None

def process_request(t: int) -> None:
    """Опрос балансировщиков и обновление метрик Prometheus."""
    for balancer_host in settings.F5_HOST:
        logging.debug(f'Iterating balancer list, current item {balancer_host}')
        
        balancer_status = get_balancer_status(balancer_host)
        if not balancer_status:
            continue

        for pool in balancer_status.keys():
            pool_members = balancer_status[pool].get('members', {})
            
            for member in pool_members.keys():
                m_data = pool_members[member]
                
                # Логика определения состояния узла
                status_reason = m_data.get('status.status-reason', '')
                monitor_status = m_data.get('monitor-status', '')
                session_status = m_data.get('session-status', '')

                if status_reason == 'Pool member has been marked down by a monitor' and monitor_status == 'down':
                    node_state = float(enums.NodeBalancingState.OUT_OF_BALANCE)
                elif 'No successful responses received before deadline' in status_reason and monitor_status == 'down':
                    node_state = float(enums.NodeBalancingState.OUT_OF_BALANCE)
                elif session_status == 'user-disabled': 
                    if status_reason == 'Forced down':
                        node_state = float(enums.NodeBalancingState.FORCED_DOWN)
                    elif status_reason == 'Pool member is available, user disabled':
                        node_state = float(enums.NodeBalancingState.STAND_BY)
                    else:
                        node_state = float(enums.NodeBalancingState.OFFLINE)
                elif session_status == 'enabled' and status_reason == 'Pool member is available':
                    node_state = float(enums.NodeBalancingState.ENABLED)
                else:
                    node_state = float(enums.NodeBalancingState.OFFLINE)

                # Подготовка меток (labels)
                labels = {
                    'balancer': str(balancer_host),
                    'address': str(m_data.get('addr', '')), 
                    'node_name': str(m_data.get('node-name', '')),
                    'pool_name': str(m_data.get('pool-name', ''))
                }

                # Обновление метрик через .labels(**labels) для чистоты кода
                node_current_connections_gauge.labels(**labels).set(float(m_data.get('serverside.cur-conns', 0)))
                node_max_connections_gauge.labels(**labels).set(float(m_data.get('serverside.max-conns', 0)))
                node_bits_in_gauge.labels(**labels).set(float(m_data.get('serverside.bits-in', 0)))
                node_bits_out_gauge.labels(**labels).set(float(m_data.get('serverside.bits-out', 0)))
                node_balancing_state_gauge.labels(**labels).set(node_state)

    time.sleep(t)

if __name__ == '__main__':
    start_http_server(int(settings.EXPORTER_PORT))
    logging.info(f'Started f5-exporter on port {settings.EXPORTER_PORT}')
    while True:
        process_request(int(settings.F5_REQUEST_INTERVAL))

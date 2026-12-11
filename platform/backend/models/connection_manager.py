from fastapi import WebSocket
from typing import Dict, List
import logging

logger = logging.getLogger("ConnectionManager")

class ConnectionManager:
    def __init__(self):
        self.active_connections: Dict[str, List[WebSocket]] = {}

    async def connect(self, client_id: str, websocket: WebSocket):
        await websocket.accept()
        if client_id not in self.active_connections:
            self.active_connections[client_id] = []
        self.active_connections[client_id].append(websocket)

    def disconnect(self, client_id: str, websocket: WebSocket = None):
        if client_id in self.active_connections:
            if websocket:
                if websocket in self.active_connections[client_id]:
                    self.active_connections[client_id].remove(websocket)
                if not self.active_connections[client_id]:
                    del self.active_connections[client_id]
            else:
                del self.active_connections[client_id]

    async def broadcast(self, message: dict):
        for connections in self.active_connections.values():
            for connection in connections:
                try:
                    await connection.send_json(message)
                except Exception as e:
                    logger.debug(f"Failed to broadcast to connection: {e}")

    async def send_to_user(self, username: str, message: dict):
        """Send a message to all connections belonging to a specific user.
        
        Connection keys are formatted as 'username:session_id'.
        """
        for compound_key, connections in list(self.active_connections.items()):
            if compound_key.startswith(f"{username}:"):
                dead_connections = []
                for connection in connections:
                    try:
                        await connection.send_json(message)
                    except Exception:
                        dead_connections.append(connection)
                for dead in dead_connections:
                    if dead in self.active_connections.get(compound_key, []):
                        self.active_connections[compound_key].remove(dead)
                if compound_key in self.active_connections and not self.active_connections[compound_key]:
                    del self.active_connections[compound_key]

    async def send_personal_message(self, message: dict, client_id: str):
        if client_id in self.active_connections:
            dead_connections = []
            for connection in self.active_connections[client_id]:
                try:
                    await connection.send_json(message)
                except Exception:
                    dead_connections.append(connection)
            for dead in dead_connections:
                if dead in self.active_connections[client_id]:
                    self.active_connections[client_id].remove(dead)
            if not self.active_connections[client_id]:
                del self.active_connections[client_id]


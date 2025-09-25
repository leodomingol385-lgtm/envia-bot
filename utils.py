#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Utilidades para el procesador de guías Envía
"""

import re
import json
import sqlite3
import imaplib
import email
from email.mime.multipart import MIMEMultipart
from pathlib import Path
from datetime import datetime, date
from typing import List, Dict, Any, Optional, Tuple
import asyncio
import aiohttp
import time
from tenacity import retry, stop_after_attempt, wait_exponential

import fitz  # PyMuPDF
import requests
from loguru import logger

def setup_logging():
    """Configure logging"""
    logger.add(
        "logs/app.log",
        rotation="10 MB",
        retention="30 days",
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level} | {message}"
    )

class GmailClient:
    """Gmail IMAP client for downloading PDFs"""
    
    def __init__(self, host: str, user: str, password: str):
        self.host = host
        self.user = user
        self.password = password
        self.imap = None
    
    async def connect(self):
        """Connect to Gmail IMAP"""
        try:
            self.imap = imaplib.IMAP4_SSL(self.host)
            self.imap.login(self.user, self.password)
            self.imap.select('INBOX')
            logger.info("📧 Conectado a Gmail IMAP")
            return True
        except Exception as e:
            logger.error(f"❌ Error conectando a Gmail: {e}")
            return False
    
    async def get_unprocessed_emails(self, search_subject: str = "planilla") -> List[Dict]:
        """Get unprocessed emails with PDF attachments"""
        if not self.imap and not await self.connect():
            return []
        
        try:
            # Search for emails with subject containing search term
            search_criteria = f'(SUBJECT "{search_subject}" UNSEEN)'
            status, messages = self.imap.search(None, search_criteria)
            
            if status != 'OK':
                return []
            
            email_ids = messages[0].split()
            emails = []
            
            for email_id in email_ids:
                status, msg_data = self.imap.fetch(email_id, '(RFC822)')
                if status == 'OK':
                    email_body = msg_data[0][1]
                    email_message = email.message_from_bytes(email_body)
                    
                    # Check if email has PDF attachments
                    has_pdf = self._has_pdf_attachment(email_message)
                    if has_pdf:
                        emails.append({
                            'id': email_id.decode(),
                            'message': email_message,
                            'timestamp': datetime.now()
                        })
            
            return emails
            
        except Exception as e:
            logger.error(f"❌ Error obteniendo emails: {e}")
            return []
    
    def _has_pdf_attachment(self, email_message) -> bool:
        """Check if email has PDF attachments"""
        for part in email_message.walk():
            if part.get_content_disposition() == 'attachment':
                filename = part.get_filename()
                if filename and filename.lower().endswith('.pdf'):
                    return True
        return False
    
    async def download_attachments(self, email_data: Dict, download_dir: Path) -> List[Path]:
        """Download PDF attachments from email"""
        downloaded_files = []
        email_message = email_data['message']
        timestamp = email_data['timestamp'].strftime("%Y%m%d_%H%M%S")
        
        try:
            attachment_count = 0
            for part in email_message.walk():
                if part.get_content_disposition() == 'attachment':
                    filename = part.get_filename()
                    if filename and filename.lower().endswith('.pdf'):
                        # Create safe filename
                        safe_filename = f"mail_{timestamp}_{attachment_count}.pdf"
                        file_path = download_dir / safe_filename
                        
                        # Save attachment
                        with open(file_path, 'wb') as f:
                            f.write(part.get_payload(decode=True))
                        
                        downloaded_files.append(file_path)
                        attachment_count += 1
                        logger.info(f"📄 Descargado: {safe_filename}")
            
            return downloaded_files
            
        except Exception as e:
            logger.error(f"❌ Error descargando attachments: {e}")
            return []
    
    async def mark_as_processed(self, email_data: Dict):
        """Mark email as processed (read)"""
        try:
            if self.imap:
                email_id = email_data['id']
                self.imap.store(email_id, '+FLAGS', '\\Seen')
                logger.debug(f"✅ Email {email_id} marcado como procesado")
        except Exception as e:
            logger.error(f"❌ Error marcando email como procesado: {e}")

class PDFExtractor:
    """Extract guides from PDF files"""
    
    def __init__(self):
        # Regex pattern for guide detection
        self.guide_pattern = re.compile(r'(\d{1,3}(?:,\d{3})+|0)\s*(\d{2}-\d-\d{6,9})(RR|CE)?\b')
    
    def extract_guides(self, pdf_path: Path) -> List[Dict[str, Any]]:
        """Extract guides and values from PDF"""
        try:
            guides = []
            doc = fitz.open(str(pdf_path))
            
            # Extract text from all pages
            full_text = ""
            for page in doc:
                full_text += page.get_text("text") + "\n"
            
            doc.close()
            
            # Find guides using regex
            matches = self.guide_pattern.finditer(full_text)
            
            for match in matches:
                value_str = match.group(1).replace(",", "")
                value = int(value_str) if value_str != "0" else 0
                guide = match.group(2).replace("-", "")  # Remove dashes
                
                guides.append({
                    "guia": guide,
                    "valor": value,
                    "contraentrega": value > 0
                })
                
                logger.debug(f"📄 Guía extraída: {guide} | Valor: {value}")
            
            logger.info(f"📄 PDF {pdf_path.name}: {len(guides)} guías extraídas")
            return guides
            
        except Exception as e:
            logger.error(f"❌ Error extrayendo guías de {pdf_path}: {e}")
            return []

class EnviaClient:
    """Client for hub.envia.co API"""
    
    def __init__(self, user: str, password: str):
        self.user = user
        self.password = password
        self.session = requests.Session()
        self.base_url = "https://hub.envia.co"
        self.user_data = {}
        self._setup_session()
    
    def _setup_session(self):
        """Setup session with common headers"""
        self.session.headers.update({
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:143.0) Gecko/20100101 Firefox/143.0',
            'Accept-Language': 'es-ES,es;q=0.8,en-US;q=0.5,en;q=0.3',
            'Connection': 'keep-alive'
        })
    
    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
    async def login(self) -> bool:
        """Login to hub.envia.co"""
        try:
            login_url = f"{self.base_url}/olmvc/seguridad/ingresar/"
            
            headers = {
                'Accept': 'application/json, text/plain, */*',
                'Referer': f'{self.base_url}/OLMVC/Seguridad/Login'
            }
            
            params = {
                'usuario': self.user,
                'password': self.password
            }
            
            logger.info("🔑 Iniciando login en hub.envia.co...")
            response = self.session.get(login_url, params=params, headers=headers)
            
            if response.status_code == 200:
                self.user_data = response.json()
                
                if self.user_data.get('Cod_Usuario'):
                    logger.info(f"✅ Login exitoso: {self.user_data.get('Nom_Usuario', '').strip()}")
                    return True
                else:
                    logger.error("❌ Login falló: Credenciales inválidas")
                    return False
            else:
                logger.error(f"❌ Login falló: HTTP {response.status_code}")
                return False
                
        except Exception as e:
            logger.error(f"❌ Error durante login: {e}")
            return False
    
    async def keep_session_alive(self) -> bool:
        """Keep session alive"""
        try:
            keep_alive_url = f"{self.base_url}/OLMVC/Guia/KeepSessionAlive"
            
            headers = {
                'Accept': '*/*',
                'Origin': self.base_url,
                'Referer': f'{self.base_url}/OLMVC/Guia/ConsultarGuia',
                'X-Requested-With': 'XMLHttpRequest',
                'Content-Length': '0'
            }
            
            response = self.session.post(keep_alive_url, headers=headers)
            return response.status_code == 200
            
        except Exception as e:
            logger.warning(f"⚠️ Error manteniendo sesión: {e}")
            return False
    
    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=2, max=8))
    async def query_guide(self, guide_number: str) -> Optional[Dict[str, Any]]:
        """Query guide information"""
        try:
            # Keep session alive
            await self.keep_session_alive()
            
            # Query URL - using the endpoint that worked in your tests
            query_url = f"{self.base_url}/OLMVC/Guia/ConsultarGuiaJSON/"
            
            headers = {
                'Accept': 'application/json, text/plain, */*',
                'Content-Type': 'application/json;charset=utf-8',
                'Origin': self.base_url,
                'Referer': f'{self.base_url}/OLMVC/Guia/ConsultarGuia',
                'X-Requested-With': 'XMLHttpRequest'
            }
            
            # Payload with all necessary fields
            payload = {
                "cons_guiasu": str(guide_number),
                "cod_regional": str(self.user_data.get('Cod_Regional', '')),
                "cod_formapago": "",
                "cod_usuario": str(self.user_data.get('Cod_Usuario', '')),
                "token": self.user_data.get('Token', '')
            }
            
            logger.debug(f"🔍 Consultando guía: {guide_number}")
            response = self.session.post(query_url, headers=headers, json=payload, timeout=30)
            
            if response.status_code == 200:
                try:
                    result = response.json()
                    logger.debug(f"✅ Consulta exitosa para guía {guide_number}")
                    return result
                except ValueError:
                    logger.warning(f"⚠️ Respuesta no JSON para guía {guide_number}")
                    return None
            elif response.status_code == 500:
                # Session might be expired, try to re-login
                logger.warning(f"🔄 Error 500 para guía {guide_number}, reintentando login...")
                if await self.login():
                    return await self.query_guide(guide_number)
                return None
            else:
                logger.warning(f"⚠️ Error {response.status_code} consultando guía {guide_number}")
                return None
                
        except Exception as e:
            logger.error(f"❌ Error consultando guía {guide_number}: {e}")
            return None

class MessageBuilder:
    """Build WhatsApp messages"""
    
    def __init__(self, country_code: str = "57"):
        self.country_code = country_code
        # Phone normalization regex
        self.phone_clean_regex = re.compile(r'[^\d]')
    
    def normalize_phone(self, phone: str) -> str:
        """Normalize phone number"""
        if not phone:
            return ""
        
        # Remove all non-digits
        clean_phone = self.phone_clean_regex.sub('', phone)
        
        # Remove leading zeros
        clean_phone = clean_phone.lstrip('0')
        
        # Add country code if needed
        if len(clean_phone) == 10:
            clean_phone = self.country_code + clean_phone
        
        # Validate length
        if len(clean_phone) < 7 or len(clean_phone) > 15:
            logger.warning(f"⚠️ Teléfono inválido: {phone} -> {clean_phone}")
            return ""
        
        return clean_phone
    
    def prepare_message(self, info: Dict[str, Any]) -> str:
        """Prepare WhatsApp message"""
        nombre = info.get('nombre', '').strip() or 'cliente'
        guia = info.get('guia', '')
        contenido = info.get('contenido', '')
        valor = info.get('valor', 0)
        remitente = info.get('remitente', '').strip().upper().replace(' ', '')
        
        # Get last digit for box location
        ultima_cifra = guia[-1] if guia and guia[-1].isdigit() else ""
        
        # Customize greeting based on sender
        if "CAN03" in remitente:
            saludo = f"¡Hola {nombre}! Tu paquete de Temu ya está en nuestra sede en Pueblo Bello."
        elif "CHAIN" in remitente:
            saludo = f"¡Hola {nombre}! Tu paquete de Chain ya está en nuestra sede en Pueblo Bello."
        elif "SHEIN" in remitente:
            saludo = f"¡Hola {nombre}! Tu paquete de Shein ya está en nuestra sede en Pueblo Bello."
        else:
            saludo = f"¡Hola {nombre}! Tu paquete ya está en nuestra sede en Pueblo Bello."
        
        # Add value line if contraentrega
        linea_valor = f"\n- Valor a pagar: **${valor:,}**".replace(",", ".") if valor > 0 else ""
        
        mensaje = (
            f"{saludo}\n\n"
            f"- Guía: {guia}\n"
            f"- Contenido: {contenido}\n"
            f"- Ubicación: Caja {ultima_cifra}{linea_valor}\n\n"
            f"- Dirección: Frente a la Magola\n"
            f"- Horario:\n"
            f"  Lun-Vie 8:00am-12:00m / 2:00pm-5:00pm\n"
            f"  Sáb 8:00am-12:00m"
        )
        
        return mensaje

class N8nClient:
    """Client for sending data to n8n webhook"""
    
    def __init__(self, webhook_url: str):
        self.webhook_url = webhook_url
    
    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=4, max=10))
    async def send_data(self, payload: Dict[str, Any]) -> bool:
        """Send data to n8n webhook"""
        try:
            headers = {
                'Content-Type': 'application/json',
                'User-Agent': 'EnviaProcessor/1.0'
            }
            
            async with aiohttp.ClientSession() as session:
                async with session.post(
                    self.webhook_url,
                    json=payload,
                    headers=headers,
                    timeout=30
                ) as response:
                    if response.status == 200:
                        logger.info(f"✅ Datos enviados a n8n: {len(payload.get('items', []))} items")
                        return True
                    else:
                        logger.error(f"❌ Error en n8n webhook: HTTP {response.status}")
                        response_text = await response.text()
                        logger.error(f"❌ Respuesta: {response_text}")
                        return False
                        
        except Exception as e:
            logger.error(f"❌ Error enviando datos a n8n: {e}")
            return False

class HistoryManager:
    """Manage processing history with SQLite"""
    
    def __init__(self, db_path: str = "data/history.db"):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(exist_ok=True)
        self._init_db()
    
    def _init_db(self):
        """Initialize SQLite database"""
        with sqlite3.connect(self.db_path) as conn:
            conn.execute('''
                CREATE TABLE IF NOT EXISTS envios_historial (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    guia TEXT NOT NULL,
                    fecha DATE NOT NULL,
                    estado TEXT,
                    telefono TEXT,
                    mensaje TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(guia, fecha)
                )
            ''')
            
            conn.execute('''
                CREATE TABLE IF NOT EXISTS clientes (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    nombre TEXT NOT NULL,
                    telefono TEXT UNIQUE NOT NULL,
                    primera_vez DATE,
                    ultima_vez DATE,
                    total_envios INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')
            
            conn.commit()
    
    def was_processed_today(self, guide_number: str) -> bool:
        """Check if guide was processed today"""
        today = date.today().isoformat()
        
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute(
                'SELECT COUNT(*) FROM envios_historial WHERE guia = ? AND fecha = ?',
                (guide_number, today)
            )
            return cursor.fetchone()[0] > 0
    
    def mark_as_processed(self, guide_number: str, estado: str = "", telefono: str = "", mensaje: str = ""):
        """Mark guide as processed today"""
        today = date.today().isoformat()
        
        with sqlite3.connect(self.db_path) as conn:
            conn.execute('''
                INSERT OR REPLACE INTO envios_historial 
                (guia, fecha, estado, telefono, mensaje)
                VALUES (?, ?, ?, ?, ?)
            ''', (guide_number, today, estado, telefono, mensaje))
            conn.commit()
    
    def add_client(self, nombre: str, telefono: str):
        """Add or update client information"""
        today = date.today().isoformat()
        
        with sqlite3.connect(self.db_path) as conn:
            # Check if client exists
            cursor = conn.execute('SELECT id, total_envios FROM clientes WHERE telefono = ?', (telefono,))
            existing = cursor.fetchone()
            
            if existing:
                # Update existing client
                conn.execute('''
                    UPDATE clientes 
                    SET ultima_vez = ?, total_envios = total_envios + 1, nombre = ?
                    WHERE telefono = ?
                ''', (today, nombre, telefono))
            else:
                # Add new client
                conn.execute('''
                    INSERT INTO clientes (nombre, telefono, primera_vez, ultima_vez, total_envios)
                    VALUES (?, ?, ?, ?, 1)
                ''', (nombre, telefono, today, today))
            
            conn.commit()
    
    def get_client_stats(self) -> Dict[str, int]:
        """Get client statistics"""
        with sqlite3.connect(self.db_path) as conn:
            cursor = conn.execute('SELECT COUNT(*), SUM(total_envios) FROM clientes')
            total_clients, total_messages = cursor.fetchone()
            
            cursor = conn.execute('SELECT COUNT(*) FROM envios_historial WHERE fecha = ?', (date.today().isoformat(),))
            today_messages = cursor.fetchone()[0]
            
            return {
                'total_clients': total_clients or 0,
                'total_messages': total_messages or 0,
                'today_messages': today_messages
            }
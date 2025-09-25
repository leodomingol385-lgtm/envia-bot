#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Servicio automatizado de procesamiento de guías Envía
Flujo: Gmail -> PDFs -> Extracción guías -> Consulta hub.envia.co -> n8n -> WhatsApp/Sheets
"""

import os
import sys
import uuid
import asyncio
from datetime import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

from loguru import logger
from dotenv import load_dotenv
import schedule
import time

from utils import (
    GmailClient,
    PDFExtractor, 
    EnviaClient,
    MessageBuilder,
    N8nClient,
    HistoryManager,
    setup_logging
)

# Load environment variables
load_dotenv()

class EnviaProcessor:
    def __init__(self):
        self.config = self._load_config()
        self.gmail_client = GmailClient(
            host=self.config['gmail_host'],
            user=self.config['gmail_user'],
            password=self.config['gmail_pass']
        )
        self.pdf_extractor = PDFExtractor()
        self.envia_client = EnviaClient(
            user=self.config['envia_user'],
            password=self.config['envia_pass']
        )
        self.message_builder = MessageBuilder(
            country_code=self.config['country_code']
        )
        self.n8n_client = N8nClient(
            webhook_url=self.config['n8n_webhook_url']
        )
        self.history_manager = HistoryManager()
        
        # Create temp directory
        self.temp_dir = Path("/tmp/pdfenv")
        self.temp_dir.mkdir(exist_ok=True)
        
    def _load_config(self) -> Dict[str, str]:
        """Load configuration from environment variables"""
        config = {
            'gmail_host': os.getenv('GMAIL_IMAP_HOST', 'imap.gmail.com'),
            'gmail_user': os.getenv('GMAIL_USER'),
            'gmail_pass': os.getenv('GMAIL_PASS'),
            'envia_user': os.getenv('ENVIA_USER'),
            'envia_pass': os.getenv('ENVIA_PASS'),
            'n8n_webhook_url': os.getenv('N8N_WEBHOOK_URL'),
            'country_code': os.getenv('COUNTRY_CODE', '57'),
            'log_level': os.getenv('LOG_LEVEL', 'INFO'),
            'schedule_minutes': int(os.getenv('SCHEDULE_MINUTES', '30')),
            'dry_run': os.getenv('DRY_RUN', 'false').lower() == 'true'
        }
        
        # Validate required config
        required = ['gmail_user', 'gmail_pass', 'envia_user', 'envia_pass', 'n8n_webhook_url']
        missing = [k for k in required if not config.get(k)]
        if missing:
            raise ValueError(f"Missing required environment variables: {missing}")
        
        return config

    async def process_guides(self, dry_run: bool = False) -> Dict[str, Any]:
        """Main processing function"""
        run_id = str(uuid.uuid4())
        timestamp = datetime.now().isoformat()
        
        logger.info(f"🚀 Iniciando procesamiento - Run ID: {run_id}")
        
        try:
            # Step 1: Download PDFs from Gmail
            pdf_files = await self._download_pdfs_from_gmail()
            if not pdf_files:
                logger.warning("📧 No se encontraron PDFs nuevos en Gmail")
                return {"status": "no_pdfs", "run_id": run_id}
            
            # Step 2: Select PDF with most guides
            selected_pdf, guides_data = self._select_best_pdf(pdf_files)
            if not guides_data:
                logger.warning("📄 No se encontraron guías en los PDFs")
                return {"status": "no_guides", "run_id": run_id}
            
            logger.info(f"📄 PDF seleccionado: {selected_pdf} con {len(guides_data)} guías")
            
            # Step 3: Login to Envia
            if not dry_run:
                login_success = await self.envia_client.login()
                if not login_success:
                    logger.error("❌ Error en login de Envia")
                    return {"status": "login_failed", "run_id": run_id}
            
            # Step 4: Query guides in Envia
            processed_items = []
            for guide_data in guides_data:
                guide_number = guide_data['guia']
                
                if dry_run:
                    logger.info(f"🔍 [DRY RUN] Procesaría guía: {guide_number}")
                    continue
                
                # Check if already processed today
                if self.history_manager.was_processed_today(guide_number):
                    logger.info(f"⏭️ Guía {guide_number} ya procesada hoy")
                    continue
                
                try:
                    guide_info = await self.envia_client.query_guide(guide_number)
                    if guide_info:
                        # Apply business rules and prepare message
                        item = self._process_guide_info(guide_data, guide_info)
                        if item:
                            processed_items.append(item)
                            
                except Exception as e:
                    logger.error(f"❌ Error consultando guía {guide_number}: {e}")
                    continue
            
            # Step 5: Send to n8n
            if processed_items and not dry_run:
                payload = {
                    "source": "gmail",
                    "run_id": run_id,
                    "timestamp": timestamp,
                    "items": processed_items
                }
                
                success = await self.n8n_client.send_data(payload)
                if success:
                    # Update history for successfully sent items
                    for item in processed_items:
                        self.history_manager.mark_as_processed(item['guia'])
                    
                    logger.info(f"✅ Enviados {len(processed_items)} items a n8n")
                    return {
                        "status": "success", 
                        "run_id": run_id,
                        "items_sent": len(processed_items)
                    }
                else:
                    logger.error("❌ Error enviando datos a n8n")
                    return {"status": "n8n_failed", "run_id": run_id}
            
            return {
                "status": "completed" if not dry_run else "dry_run_completed",
                "run_id": run_id,
                "items_processed": len(processed_items)
            }
            
        except Exception as e:
            logger.error(f"❌ Error en procesamiento: {e}")
            return {"status": "error", "run_id": run_id, "error": str(e)}
        
        finally:
            # Cleanup temp files
            self._cleanup_temp_files()

    async def _download_pdfs_from_gmail(self) -> List[Path]:
        """Download PDF attachments from Gmail"""
        try:
            unprocessed_emails = await self.gmail_client.get_unprocessed_emails()
            pdf_files = []
            
            for email in unprocessed_emails:
                attachments = await self.gmail_client.download_attachments(
                    email, 
                    self.temp_dir
                )
                pdf_files.extend([f for f in attachments if f.suffix.lower() == '.pdf'])
                
                # Mark email as processed
                await self.gmail_client.mark_as_processed(email)
            
            return pdf_files
            
        except Exception as e:
            logger.error(f"❌ Error descargando PDFs de Gmail: {e}")
            return []

    def _select_best_pdf(self, pdf_files: List[Path]) -> tuple[Optional[Path], List[Dict]]:
        """Select PDF with most guides"""
        best_pdf = None
        best_guides = []
        max_guides = 0
        
        for pdf_file in pdf_files:
            try:
                guides = self.pdf_extractor.extract_guides(pdf_file)
                if len(guides) > max_guides:
                    max_guides = len(guides)
                    best_pdf = pdf_file
                    best_guides = guides
                    
            except Exception as e:
                logger.error(f"❌ Error procesando PDF {pdf_file}: {e}")
                continue
        
        return best_pdf, best_guides

    def _process_guide_info(self, guide_data: Dict, guide_info: Dict) -> Optional[Dict]:
        """Process guide information and apply business rules"""
        try:
            # Extract relevant info
            estado = guide_info.get('Estado', '').upper()
            ciudad = guide_info.get('Nom_CiudadD', '').upper()
            nombre = guide_info.get('Nom_Destinatario', '').strip()
            telefono = guide_info.get('Tel_Destinatario', '').strip()
            direccion = guide_info.get('Dir_Destinatario', '').strip()
            valor_total = guide_info.get('Valor_Total', 0)
            contenido = guide_info.get('Dice_Contener', '').strip()
            
            # Normalize phone number
            telefono_norm = self.message_builder.normalize_phone(telefono)
            
            # Apply business rules
            should_send = (
                estado == 'EN REPARTO' and 
                'PUEBLO BELLO' in ciudad and 
                telefono_norm
            )
            
            # Prepare message
            message = ""
            if should_send:
                message = self.message_builder.prepare_message({
                    'nombre': nombre,
                    'guia': guide_data['guia'],
                    'contenido': contenido,
                    'valor': guide_data['valor'],
                    'remitente': guide_info.get('Nom_Remitente', '')
                })
            
            return {
                "guia": guide_data['guia'],
                "estado": estado,
                "nombre": nombre,
                "direccion": direccion,
                "telefono": telefono_norm,
                "valor": guide_data['valor'],
                "mensaje": message,
                "should_send": should_send,
                "meta": {
                    "raw_response": guide_info,
                    "extracted_from_pdf": guide_data
                }
            }
            
        except Exception as e:
            logger.error(f"❌ Error procesando info de guía: {e}")
            return None

    def _cleanup_temp_files(self):
        """Clean up temporary PDF files"""
        try:
            for file in self.temp_dir.glob("*.pdf"):
                file.unlink()
            logger.info("🧹 Archivos temporales limpiados")
        except Exception as e:
            logger.warning(f"⚠️ Error limpiando archivos temporales: {e}")

def run_scheduled():
    """Run the scheduled processing"""
    processor = EnviaProcessor()
    result = asyncio.run(processor.process_guides())
    logger.info(f"📊 Resultado del procesamiento: {result}")

def main():
    """Main entry point"""
    # Setup logging
    setup_logging()
    
    # Check for command line arguments
    if len(sys.argv) > 1:
        if sys.argv[1] == "--dry-run":
            logger.info("🧪 Ejecutando en modo DRY RUN")
            processor = EnviaProcessor()
            result = asyncio.run(processor.process_guides(dry_run=True))
            logger.info(f"📊 Resultado DRY RUN: {result}")
            return
        elif sys.argv[1] == "--once":
            logger.info("▶️ Ejecutando una sola vez")
            run_scheduled()
            return
    
    # Setup scheduler
    processor = EnviaProcessor()
    schedule_minutes = processor.config['schedule_minutes']
    
    schedule.every(schedule_minutes).minutes.do(run_scheduled)
    
    logger.info(f"⏰ Servicio iniciado. Ejecutándose cada {schedule_minutes} minutos")
    logger.info("🔄 Presiona Ctrl+C para detener")
    
    # Run immediately once
    run_scheduled()
    
    # Keep running
    try:
        while True:
            schedule.run_pending()
            time.sleep(60)
    except KeyboardInterrupt:
        logger.info("👋 Servicio detenido por el usuario")

if __name__ == "__main__":
    main()
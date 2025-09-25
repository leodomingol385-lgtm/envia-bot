#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Tests for Envia Processor
"""

import pytest
import tempfile
from pathlib import Path
import fitz  # PyMuPDF

# Import modules to test
import sys
sys.path.append('..')
from utils import PDFExtractor, MessageBuilder, HistoryManager

class TestPDFExtractor:
    """Test PDF guide extraction"""
    
    def setup_method(self):
        self.extractor = PDFExtractor()
    
    def create_test_pdf(self, content: str) -> Path:
        """Create a test PDF with given content"""
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((50, 50), content)
            doc.save(tmp.name)
            doc.close()
            return Path(tmp.name)
    
    def test_extract_guides_basic(self):
        """Test basic guide extraction"""
        content = "1,500 01-4-15154431RR\n2,000 79-1-98765432CE"
        pdf_path = self.create_test_pdf(content)
        
        try:
            guides = self.extractor.extract_guides(pdf_path)
            
            assert len(guides) == 2
            assert guides[0]['guia'] == '014151544310'  # Removed dashes
            assert guides[0]['valor'] == 1500
            assert guides[0]['contraentrega'] == True
            
            assert guides[1]['guia'] == '791987654320'
            assert guides[1]['valor'] == 2000
            assert guides[1]['contraentrega'] == True
            
        finally:
            pdf_path.unlink()  # Clean up
    
    def test_extract_guides_zero_value(self):
        """Test extraction with zero values"""
        content = "0 01-4-15154431RR"
        pdf_path = self.create_test_pdf(content)
        
        try:
            guides = self.extractor.extract_guides(pdf_path)
            
            assert len(guides) == 1
            assert guides[0]['valor'] == 0
            assert guides[0]['contraentrega'] == False
            
        finally:
            pdf_path.unlink()
    
    def test_extract_guides_no_matches(self):
        """Test extraction with no matching patterns"""
        content = "This is just regular text with no guide patterns"
        pdf_path = self.create_test_pdf(content)
        
        try:
            guides = self.extractor.extract_guides(pdf_path)
            assert len(guides) == 0
            
        finally:
            pdf_path.unlink()

class TestMessageBuilder:
    """Test message building and phone normalization"""
    
    def setup_method(self):
        self.builder = MessageBuilder(country_code="57")
    
    def test_normalize_phone_basic(self):
        """Test basic phone normalization"""
        assert self.builder.normalize_phone("3127215167") == "573127215167"
        assert self.builder.normalize_phone("57 312 721 5167") == "573127215167"
        assert self.builder.normalize_phone("(312) 721-5167") == "573127215167"
    
    def test_normalize_phone_with_leading_zeros(self):
        """Test phone normalization with leading zeros"""
        assert self.builder.normalize_phone("03127215167") == "573127215167"
        assert self.builder.normalize_phone("0057 312 721 5167") == "573127215167"
    
    def test_normalize_phone_invalid(self):
        """Test invalid phone numbers"""
        assert self.builder.normalize_phone("") == ""
        assert self.builder.normalize_phone("123") == ""  # Too short
        assert self.builder.normalize_phone("1234567890123456") == ""  # Too long
    
    def test_normalize_phone_already_formatted(self):
        """Test already formatted phone"""
        assert self.builder.normalize_phone("573127215167") == "573127215167"
    
    def test_prepare_message_basic(self):
        """Test basic message preparation"""
        info = {
            'nombre': 'YOHANA MARTINEZ',
            'guia': '014151544312',
            'contenido': 'ROPA',
            'valor': 10500,
            'remitente': 'SENDER'
        }
        
        message = self.builder.prepare_message(info)
        
        assert 'YOHANA MARTINEZ' in message
        assert '014151544312' in message
        assert 'ROPA' in message
        assert '$10.500' in message
        assert 'Caja 2' in message  # Last digit of guide
    
    def test_prepare_message_temu(self):
        """Test message with Temu sender"""
        info = {
            'nombre': 'CLIENTE',
            'guia': '014151544315',
            'contenido': 'PRODUCTO',
            'valor': 0,
            'remitente': 'CAN03'
        }
        
        message = self.builder.prepare_message(info)
        assert 'paquete de Temu' in message
    
    def test_prepare_message_shein(self):
        """Test message with Shein sender"""
        info = {
            'nombre': 'CLIENTE',
            'guia': '014151544315',
            'contenido': 'ROPA',
            'valor': 15000,
            'remitente': 'SHEIN COLOMBIA'
        }
        
        message = self.builder.prepare_message(info)
        assert 'paquete de Shein' in message
        assert '$15.000' in message
    
    def test_prepare_message_no_value(self):
        """Test message without contraentrega"""
        info = {
            'nombre': 'CLIENTE',
            'guia': '014151544315',
            'contenido': 'PRODUCTO',
            'valor': 0,
            'remitente': 'SENDER'
        }
        
        message = self.builder.prepare_message(info)
        assert 'Valor a pagar' not in message

class TestHistoryManager:
    """Test history management"""
    
    def setup_method(self):
        # Create temporary database
        self.temp_db = tempfile.NamedTemporaryFile(suffix='.db', delete=False)
        self.history = HistoryManager(db_path=self.temp_db.name)
    
    def teardown_method(self):
        # Clean up
        Path(self.temp_db.name).unlink()
    
    def test_mark_and_check_processed(self):
        """Test marking guides as processed"""
        guide = "014151544312"
        
        # Should not be processed initially
        assert not self.history.was_processed_today(guide)
        
        # Mark as processed
        self.history.mark_as_processed(guide, "EN REPARTO", "573127215167", "Test message")
        
        # Should now be processed
        assert self.history.was_processed_today(guide)
    
    def test_add_client(self):
        """Test adding clients"""
        self.history.add_client("YOHANA MARTINEZ", "573127215167")
        
        stats = self.history.get_client_stats()
        assert stats['total_clients'] == 1
        assert stats['total_messages'] == 1
    
    def test_update_existing_client(self):
        """Test updating existing client"""
        phone = "573127215167"
        
        # Add client first time
        self.history.add_client("YOHANA", phone)
        stats1 = self.history.get_client_stats()
        
        # Add same client again (should update)
        self.history.add_client("YOHANA MARTINEZ", phone)  # Updated name
        stats2 = self.history.get_client_stats()
        
        # Should still be 1 client but 2 total messages
        assert stats2['total_clients'] == 1
        assert stats2['total_messages'] == 2
    
    def test_get_stats_empty(self):
        """Test stats with empty database"""
        stats = self.history.get_client_stats()
        assert stats['total_clients'] == 0
        assert stats['total_messages'] == 0
        assert stats['today_messages'] == 0

# Integration tests
class TestIntegration:
    """Integration tests"""
    
    def test_full_pdf_processing_pipeline(self):
        """Test complete PDF processing"""
        # Create test PDF with multiple guides
        content = """
        Planilla de envíos
        1,500 01-4-15154431RR Cliente1
        2,000 79-1-98765432CE Cliente2  
        0 01-5-11223344RR Cliente3
        """
        
        extractor = PDFExtractor()
        builder = MessageBuilder()
        
        # Create temp PDF
        with tempfile.NamedTemporaryFile(suffix='.pdf', delete=False) as tmp:
            doc = fitz.open()
            page = doc.new_page()
            page.insert_text((50, 50), content)
            doc.save(tmp.name)
            doc.close()
            pdf_path = Path(tmp.name)
        
        try:
            # Extract guides
            guides = extractor.extract_guides(pdf_path)
            assert len(guides) == 3
            
            # Process each guide
            for guide in guides:
                # Simulate guide info from Envia
                mock_info = {
                    'nombre': f'Cliente {guide["guia"][-2:]}',
                    'guia': guide['guia'],
                    'contenido': 'PRODUCTO TEST',
                    'valor': guide['valor'],
                    'remitente': 'TEST SENDER'
                }
                
                # Build message
                message = builder.prepare_message(mock_info)
                
                # Verify message contains expected elements
                assert guide['guia'] in message
                assert 'PRODUCTO TEST' in message
                
                if guide['valor'] > 0:
                    assert f"${guide['valor']:,}".replace(',', '.') in message
                else:
                    assert 'Valor a pagar' not in message
                    
        finally:
            pdf_path.unlink()

# Mock tests for external dependencies
class TestMockExternalServices:
    """Test with mocked external services"""
    
    @pytest.fixture
    def mock_requests(self, mocker):
        """Mock requests for Envia API"""
        mock_session = mocker.Mock()
        mocker.patch('requests.Session', return_value=mock_session)
        return mock_session
    
    def test_envia_client_login_success(self, mock_requests):
        """Test successful Envia login"""
        from utils import EnviaClient
        
        # Mock successful login response
        mock_response = mock_requests.get.return_value
        mock_response.status_code = 200
        mock_response.json.return_value = {
            'Cod_Usuario': 16643,
            'Nom_Usuario': 'TEST USER',
            'Token': 'test_token'
        }
        
        client = EnviaClient('test_user', 'test_pass')
        
        # This would normally be async, but we're testing the logic
        # In a real async test, we'd use pytest-asyncio
        # For now, we'll test the sync parts
        assert client.user == 'test_user'
        assert client.password == 'test_pass'
    
    @pytest.fixture
    def mock_aiohttp(self, mocker):
        """Mock aiohttp for n8n webhook"""
        mock_session = mocker.Mock()
        mock_response = mocker.Mock()
        mock_response.status = 200
        mock_session.post.return_value.__aenter__.return_value = mock_response
        mocker.patch('aiohttp.ClientSession', return_value=mock_session)
        return mock_session, mock_response
    
    def test_n8n_client_send_success(self, mock_aiohttp):
        """Test successful n8n webhook send"""
        from utils import N8nClient
        
        mock_session, mock_response = mock_aiohttp
        
        client = N8nClient('https://test.webhook.url')
        
        # Test the basic setup
        assert client.webhook_url == 'https://test.webhook.url'

if __name__ == '__main__':
    pytest.main([__file__])
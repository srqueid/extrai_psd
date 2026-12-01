"""
Servidor Web Flask para o Extrator de PSD
Interface interativa, visualização de camadas e exportação em ZIP ou pasta local.
"""

import io
import os
import sys
import uuid
import socket
import logging
import tempfile
import webbrowser
import threading
from typing import Dict
from flask import Flask, render_template, request, jsonify, send_file, Response
from PIL import Image

from extractor import (
    PSDExtractor,
    generate_combined_web_mobile_html,
    export_combined_html_to_zip,
    export_combined_html_to_directory,
)

# Configuração da aplicação Flask
app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 500 * 1024 * 1024  # 500 MB limite para PSDs pesados

# Armazenamento temporário de sessões em memória / diretório temporário
SESSIONS: Dict[str, Dict] = {}
TEMP_DIR = tempfile.mkdtemp(prefix="psd_extractor_")

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("PSDExtractorApp")


def get_available_port(default_port=5000):
    """Encontra uma porta disponível iniciando na porta padrão."""
    port = default_port
    while port < 65535:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            if s.connect_ex(('127.0.0.1', port)) != 0:
                return port
            port += 1
    return default_port


@app.route('/')
def index():
    """Página principal da interface web."""
    return render_template('index.html')


@app.route('/api/upload', methods=['POST'])
def upload_psd():
    """Recebe o upload do arquivo PSD e processa sua estrutura."""
    if 'file' not in request.files:
        return jsonify({"error": "Nenhum arquivo enviado"}), 400

    file = request.files['file']
    if not file or not file.filename:
        return jsonify({"error": "Arquivo inválido ou vazio"}), 400

    filename = file.filename
    if not filename.lower().endswith(('.psd', '.psb')):
        return jsonify({"error": "Formato não suportado. Por favor, envie um arquivo .psd ou .psb"}), 400

    session_id = str(uuid.uuid4())
    session_file_path = os.path.join(TEMP_DIR, f"{session_id}_{filename}")
    file.save(session_file_path)

    try:
        extractor = PSDExtractor(session_file_path, filename=filename)
        info = extractor.get_info()
        layers = extractor.get_layers_info()

        SESSIONS[session_id] = {
            "path": session_file_path,
            "filename": filename,
            "extractor": extractor,
            "thumbs_cache": {}
        }

        return jsonify({
            "session_id": session_id,
            "info": info,
            "layers": layers
        })
    except Exception as e:
        logger.error(f"Erro ao processar PSD: {e}", exc_info=True)
        if os.path.exists(session_file_path):
            try:
                os.remove(session_file_path)
            except Exception:
                pass
        return jsonify({"error": f"Falha ao ler o arquivo PSD: {str(e)}"}), 500


@app.route('/api/preview/<session_id>')
def get_preview(session_id):
    """Retorna a imagem completa (composite) do PSD em tamanho otimizado para pré-visualização."""
    session = SESSIONS.get(session_id)
    if not session:
        return "Sessão não encontrada", 404

    try:
        extractor: PSDExtractor = session["extractor"]
        comp = extractor.get_composite_image()
        if not comp:
            return "Imagem indisponível", 404

        # Redimensiona proporcionalmente para preview leve se for gigantesca
        max_dim = 1600
        preview_img = comp.copy()
        if preview_img.width > max_dim or preview_img.height > max_dim:
            preview_img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)

        img_io = io.BytesIO()
        preview_img.save(img_io, format="PNG", optimize=True)
        img_io.seek(0)

        return send_file(img_io, mimetype="image/png")
    except Exception as e:
        logger.error(f"Erro ao gerar preview do PSD: {e}")
        return str(e), 500


@app.route('/api/thumbnail/<session_id>/<int:layer_index>')
def get_thumbnail(session_id, layer_index):
    """Retorna o thumbnail da camada especificada."""
    session = SESSIONS.get(session_id)
    if not session:
        return "Sessão não encontrada", 404

    thumbs_cache = session["thumbs_cache"]
    if layer_index in thumbs_cache:
        return send_file(io.BytesIO(thumbs_cache[layer_index]), mimetype="image/png")

    try:
        extractor: PSDExtractor = session["extractor"]
        layer_img = extractor.render_layer_image(layer_index, mode="cropped", format_type="PNG")

        if layer_img is None:
            # Cria thumbnail vazio / placeholder
            placeholder = Image.new("RGBA", (80, 80), (200, 200, 200, 30))
            img_io = io.BytesIO()
            placeholder.save(img_io, format="PNG")
            img_io.seek(0)
            return send_file(img_io, mimetype="image/png")

        thumb = extractor.generate_thumbnail(layer_img, max_size=(160, 160))
        img_io = io.BytesIO()
        thumb.save(img_io, format="PNG")
        thumb_bytes = img_io.getvalue()
        thumbs_cache[layer_index] = thumb_bytes

        img_io.seek(0)
        return send_file(img_io, mimetype="image/png")
    except Exception as e:
        logger.error(f"Erro ao gerar thumbnail da camada {layer_index}: {e}")
        placeholder = Image.new("RGBA", (80, 80), (255, 0, 0, 50))
        img_io = io.BytesIO()
        placeholder.save(img_io, format="PNG")
        img_io.seek(0)
        return send_file(img_io, mimetype="image/png")


@app.route('/api/export/single/<session_id>/<int:layer_index>')
def export_single_layer(session_id, layer_index):
    """Exporta e baixa diretamente uma única camada."""
    session = SESSIONS.get(session_id)
    if not session:
        return "Sessão não encontrada", 404

    mode = request.args.get("mode", "cropped")
    format_type = request.args.get("format", "PNG").upper()
    quality = int(request.args.get("quality", 90))

    try:
        extractor: PSDExtractor = session["extractor"]
        layer_info = next((l for l in extractor.get_layers_info() if l["index"] == layer_index), None)
        layer_img = extractor.render_layer_image(layer_index, mode=mode, format_type=format_type)

        if not layer_img:
            return "Camada não pôde ser renderizada", 400

        ext = "jpg" if format_type in ["JPG", "JPEG"] else format_type.lower()
        save_format = "JPEG" if ext == "jpg" else format_type
        clean_name = layer_info["safe_name"] if layer_info else f"camada_{layer_index+1}"
        filename = f"{clean_name}.{ext}"

        img_io = io.BytesIO()
        save_kwargs = {"format": save_format}
        if save_format in ["JPEG", "WEBP"]:
            save_kwargs["quality"] = quality
        layer_img.save(img_io, **save_kwargs)
        img_io.seek(0)

        mime = "image/jpeg" if ext == "jpg" else f"image/{ext}"
        return send_file(img_io, mimetype=mime, as_attachment=True, download_name=filename)
    except Exception as e:
        logger.error(f"Erro na exportação avulsa: {e}")
        return str(e), 500


@app.route('/api/export/zip', methods=['POST'])
def export_zip():
    """Gera um arquivo ZIP com as camadas selecionadas e/ou o composite."""
    data = request.json or {}
    session_id = data.get("session_id")
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify({"error": "Sessão não encontrada"}), 404

    selected_indices = data.get("selected_indices", [])
    include_composite = bool(data.get("include_composite", False))
    mode = data.get("mode", "cropped")
    format_type = data.get("format", "PNG").upper()
    quality = int(data.get("quality", 90))

    if not selected_indices and not include_composite:
        return jsonify({"error": "Nenhuma camada ou imagem composta foi selecionada para exportar"}), 400

    try:
        extractor: PSDExtractor = session["extractor"]
        zip_buffer = extractor.export_selection_to_zip(
            selected_indices=selected_indices,
            include_composite=include_composite,
            mode=mode,
            format_type=format_type,
            quality=quality
        )

        base_name = os.path.splitext(session["filename"])[0]
        zip_filename = f"{base_name}_imagens_extraidas.zip"

        return send_file(
            zip_buffer,
            mimetype="application/zip",
            as_attachment=True,
            download_name=zip_filename
        )
    except Exception as e:
        logger.error(f"Erro ao gerar ZIP: {e}", exc_info=True)
        return jsonify({"error": f"Erro ao gerar ZIP: {str(e)}"}), 500


@app.route('/api/export/folder', methods=['POST'])
def export_folder():
    """Salva as imagens diretamente em uma pasta local do computador."""
    data = request.json or {}
    session_id = data.get("session_id")
    session = SESSIONS.get(session_id)
    if not session:
        return jsonify({"error": "Sessão não encontrada"}), 404

    output_dir = data.get("output_dir", "").strip()
    if not output_dir:
        return jsonify({"error": "Caminho da pasta de destino não informado"}), 400

    selected_indices = data.get("selected_indices", [])
    include_composite = bool(data.get("include_composite", False))
    mode = data.get("mode", "cropped")
    format_type = data.get("format", "PNG").upper()
    quality = int(data.get("quality", 90))

    try:
        extractor: PSDExtractor = session["extractor"]
        saved_files = extractor.export_to_directory(
            output_dir=output_dir,
            selected_indices=selected_indices,
            include_composite=include_composite,
            mode=mode,
            format_type=format_type,
            quality=quality
        )

        return jsonify({
            "success": True,
            "saved_count": len(saved_files),
            "output_dir": output_dir,
            "files": [os.path.basename(f) for f in saved_files]
        })
    except Exception as e:
        logger.error(f"Erro ao salvar na pasta local: {e}", exc_info=True)
        return jsonify({"error": f"Erro ao salvar na pasta: {str(e)}"}), 500


# ========================================================
# ROTAS PARA GERAÇÃO E EXPORTAÇÃO HTML (WEB & MOBILE)
# ========================================================

def _parse_query_indices(param_name: str):
    """Lê lista de índices inteiros de um query param (?param=0,2,3)."""
    if param_name not in request.args:
        return None
    raw = request.args.get(param_name, "")
    return [int(x) for x in raw.split(",") if x.strip().isdigit()]


def _extract_combined_request(data: Dict, fallback_web_sid: str = None):
    """Extrai extratores e opções combinadas de Web + Mobile a partir do payload JSON."""
    web_sid = data.get("web_session_id") or data.get("session_id") or fallback_web_sid
    mobile_sid = data.get("mobile_session_id")

    web_session = SESSIONS.get(web_sid) if web_sid else None
    mobile_session = SESSIONS.get(mobile_sid) if mobile_sid else None

    web_extractor = web_session["extractor"] if web_session else None
    mobile_extractor = mobile_session["extractor"] if mobile_session else None

    web_indices = data.get("web_selected_indices")
    if web_indices is None and "selected_indices" in data:
        web_indices = data.get("selected_indices")

    mobile_indices = data.get("mobile_selected_indices")

    primary_session = web_session or mobile_session
    default_base_name = os.path.splitext(primary_session["filename"])[0] if primary_session else "banner"

    return {
        "web_extractor": web_extractor,
        "web_selected_indices": web_indices,
        "mobile_extractor": mobile_extractor,
        "mobile_selected_indices": mobile_indices,
        "component_slug": (data.get("component_slug") or "").strip() or None,
        "image_prefix": (data.get("image_prefix") or "").strip() or None,
        "images_base_url": (data.get("images_base_url") or "").strip(),
        "fit_to_selection": bool(data.get("fit_to_selection", False)),
        "title": (data.get("title") or "").strip() or None,
        "base_name": default_base_name,
    }


@app.route('/api/html/preview', methods=['GET', 'POST'])
@app.route('/api/html/preview/<session_id>', methods=['GET', 'POST'])
def get_html_preview(session_id=None):
    """
    Retorna o HTML combinado Web & Mobile (com imagens embutidas em Base64)
    para pré-visualização ao vivo no iframe ou em nova aba.
    """
    if request.method == 'POST':
        data = request.json or {}
        params = _extract_combined_request(data, fallback_web_sid=session_id)
    else:
        web_sid = request.args.get("web_sid") or session_id
        mobile_sid = request.args.get("mobile_sid")
        web_session = SESSIONS.get(web_sid) if web_sid else None
        mobile_session = SESSIONS.get(mobile_sid) if mobile_sid else None
        params = {
            "web_extractor": web_session["extractor"] if web_session else None,
            "web_selected_indices": _parse_query_indices("web_selected") if "web_selected" in request.args else _parse_query_indices("selected"),
            "mobile_extractor": mobile_session["extractor"] if mobile_session else None,
            "mobile_selected_indices": _parse_query_indices("mobile_selected"),
            "component_slug": (request.args.get("slug") or "").strip() or None,
            "image_prefix": (request.args.get("prefix") or "").strip() or None,
            "images_base_url": "",
            "fit_to_selection": request.args.get("fit", "false").lower() == "true",
            "title": (request.args.get("title") or "").strip() or None,
            "base_name": "banner",
        }

    if params["web_extractor"] is None and params["mobile_extractor"] is None:
        return "Sessão não encontrada", 404

    try:
        html_code, _ = generate_combined_web_mobile_html(
            web_extractor=params["web_extractor"],
            web_selected_indices=params["web_selected_indices"],
            mobile_extractor=params["mobile_extractor"],
            mobile_selected_indices=params["mobile_selected_indices"],
            embed_base64=True,
            component_slug=params["component_slug"],
            image_prefix=params["image_prefix"],
            fit_to_selection=params["fit_to_selection"],
            title=params["title"]
        )
        return Response(html_code, mimetype="text/html")
    except Exception as e:
        logger.error(f"Erro ao gerar preview HTML: {e}", exc_info=True)
        return str(e), 500


@app.route('/api/html/code', methods=['POST'])
@app.route('/api/html/code/<session_id>', methods=['POST'])
def get_html_code(session_id=None):
    """Retorna o código HTML completo combinando PSD Web e PSD Mobile para cópia e integração."""
    data = request.json or {}
    params = _extract_combined_request(data, fallback_web_sid=session_id)
    if params["web_extractor"] is None and params["mobile_extractor"] is None:
        return jsonify({"error": "Sessão não encontrada"}), 404

    try:
        html_code, _ = generate_combined_web_mobile_html(
            web_extractor=params["web_extractor"],
            web_selected_indices=params["web_selected_indices"],
            mobile_extractor=params["mobile_extractor"],
            mobile_selected_indices=params["mobile_selected_indices"],
            embed_base64=False,
            images_base_url=params["images_base_url"] or "images",
            component_slug=params["component_slug"],
            image_prefix=params["image_prefix"],
            fit_to_selection=params["fit_to_selection"],
            title=params["title"]
        )
        return jsonify({
            "html": html_code,
            "css": ""
        })
    except Exception as e:
        logger.error(f"Erro ao extrair código HTML: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


@app.route('/api/html/export/zip', methods=['POST'])
def export_html_zip():
    """Gera pacote .ZIP contendo index.html (Web & Mobile combinados) e pasta images/ com todas as peças selecionadas."""
    data = request.json or {}
    params = _extract_combined_request(data)
    if params["web_extractor"] is None and params["mobile_extractor"] is None:
        return jsonify({"error": "Sessão não encontrada"}), 404

    has_web_sel = params["web_extractor"] is not None and bool(params["web_selected_indices"])
    has_mob_sel = params["mobile_extractor"] is not None and bool(params["mobile_selected_indices"])
    if not has_web_sel and not has_mob_sel:
        return jsonify({"error": "Selecione ao menos uma camada (Web ou Mobile) para gerar o HTML"}), 400

    try:
        zip_buffer = export_combined_html_to_zip(
            web_extractor=params["web_extractor"],
            web_selected_indices=params["web_selected_indices"],
            mobile_extractor=params["mobile_extractor"],
            mobile_selected_indices=params["mobile_selected_indices"],
            images_base_url=params["images_base_url"] or "images",
            component_slug=params["component_slug"],
            image_prefix=params["image_prefix"],
            fit_to_selection=params["fit_to_selection"],
            title=params["title"]
        )

        zip_filename = f"{params['base_name']}_web_mobile.zip"
        return send_file(
            zip_buffer,
            mimetype="application/zip",
            as_attachment=True,
            download_name=zip_filename
        )
    except Exception as e:
        logger.error(f"Erro ao exportar ZIP de HTML: {e}", exc_info=True)
        return jsonify({"error": f"Erro ao exportar ZIP: {str(e)}"}), 500


@app.route('/api/html/export/single', methods=['POST'])
def export_html_single():
    """
    Exporta um único arquivo .html combinando Web & Mobile.
    Se images_base_url for informada, referencia as imagens pela URL informada;
    caso contrário, embute as imagens em Base64.
    """
    data = request.json or {}
    params = _extract_combined_request(data)
    if params["web_extractor"] is None and params["mobile_extractor"] is None:
        return jsonify({"error": "Sessão não encontrada"}), 404

    has_web_sel = params["web_extractor"] is not None and bool(params["web_selected_indices"])
    has_mob_sel = params["mobile_extractor"] is not None and bool(params["mobile_selected_indices"])
    if not has_web_sel and not has_mob_sel:
        return jsonify({"error": "Selecione ao menos uma camada (Web ou Mobile) para gerar o HTML"}), 400

    custom_base_url = params["images_base_url"]
    if "embed_base64" in data:
        embed_base64 = bool(data.get("embed_base64"))
    else:
        embed_base64 = not bool(custom_base_url)

    try:
        html_code, _ = generate_combined_web_mobile_html(
            web_extractor=params["web_extractor"],
            web_selected_indices=params["web_selected_indices"],
            mobile_extractor=params["mobile_extractor"],
            mobile_selected_indices=params["mobile_selected_indices"],
            embed_base64=embed_base64,
            images_base_url=custom_base_url or "images",
            component_slug=params["component_slug"],
            image_prefix=params["image_prefix"],
            fit_to_selection=params["fit_to_selection"],
            title=params["title"]
        )

        filename = f"{params['base_name']}_web_mobile.html"
        return send_file(
            io.BytesIO(html_code.encode("utf-8")),
            mimetype="text/html",
            as_attachment=True,
            download_name=filename
        )
    except Exception as e:
        logger.error(f"Erro ao exportar HTML único: {e}", exc_info=True)
        return jsonify({"error": f"Erro ao exportar HTML: {str(e)}"}), 500


@app.route('/api/html/export/folder', methods=['POST'])
def export_html_folder():
    """Salva index.html (Web & Mobile combinados) e a pasta images/ diretamente em uma pasta local."""
    data = request.json or {}
    params = _extract_combined_request(data)
    if params["web_extractor"] is None and params["mobile_extractor"] is None:
        return jsonify({"error": "Sessão não encontrada"}), 404

    output_dir = data.get("output_dir", "").strip()
    if not output_dir:
        return jsonify({"error": "Caminho da pasta de destino não informado"}), 400

    has_web_sel = params["web_extractor"] is not None and bool(params["web_selected_indices"])
    has_mob_sel = params["mobile_extractor"] is not None and bool(params["mobile_selected_indices"])
    if not has_web_sel and not has_mob_sel:
        return jsonify({"error": "Selecione ao menos uma camada (Web ou Mobile) para gerar o HTML"}), 400

    embed_base64 = bool(data.get("embed_base64", False))

    try:
        saved_paths = export_combined_html_to_directory(
            output_dir=output_dir,
            web_extractor=params["web_extractor"],
            web_selected_indices=params["web_selected_indices"],
            mobile_extractor=params["mobile_extractor"],
            mobile_selected_indices=params["mobile_selected_indices"],
            embed_base64=embed_base64,
            images_base_url=params["images_base_url"] or "images",
            component_slug=params["component_slug"],
            image_prefix=params["image_prefix"],
            fit_to_selection=params["fit_to_selection"],
            title=params["title"]
        )

        return jsonify({
            "success": True,
            "saved_count": len(saved_paths),
            "output_dir": output_dir,
            "files": [os.path.basename(p) for p in saved_paths]
        })
    except Exception as e:
        logger.error(f"Erro ao salvar HTML na pasta: {e}", exc_info=True)
        return jsonify({"error": f"Erro ao salvar HTML na pasta: {str(e)}"}), 500


def open_browser(port):
    """Abre o navegador automaticamente."""
    url = f"http://127.0.0.1:{port}"
    webbrowser.open(url)


def run_app(port=None, auto_open=True):
    """Inicia o servidor web."""
    if port is None:
        port = get_available_port(5000)

    print(f"\n=======================================================")
    print(f"  EXTRATOR DE IMAGENS DE PSD (Photoshop)")
    print(f"  Servidor rodando em: http://127.0.0.1:{port}")
    print(f"  Pressione Ctrl+C para encerrar o servidor.")
    print(f"=======================================================\n")

    if auto_open:
        threading.Timer(1.0, open_browser, args=(port,)).start()

    app.run(host="127.0.0.1", port=port, debug=False)


if __name__ == "__main__":
    port_arg = int(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1].isdigit() else None
    run_app(port=port_arg, auto_open=True)

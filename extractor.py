"""
Módulo de Extração de Imagens e Camadas de PSD (Photoshop)
Utiliza psd-tools e Pillow para manipulação e exportação.
"""

import io
import os
import re
import html
import base64
import zipfile
import unicodedata
from typing import Dict, List, Optional, Tuple, Any
from PIL import Image
from psd_tools import PSDImage
from psd_tools.api.layers import Layer, Group


def fmt_pct(val: float) -> str:
    """Formata porcentagem CSS de forma limpa (ex: 0.0000 -> '0', 100.0000 -> '100', 18.7500 -> '18.75')."""
    s = f"{val:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


def slugify_css(text: str, fallback: str = "psd") -> str:
    """Gera um slug CSS válido em minúsculas (ex: 'cab CAT barcos tela' -> 'cab-cat-barcos-tela')."""
    if not text or not text.strip():
        return fallback
    normalized = unicodedata.normalize("NFKD", text.strip())
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii").lower()
    slug = re.sub(r"[^a-z0-9]+", "-", ascii_only).strip("-")
    if not slug:
        return fallback
    if slug[0].isdigit():
        slug = f"p-{slug}"
    return slug[:48].rstrip("-") or fallback


def sanitize_web_filename(name: str, fallback: str = "camada", max_len: int = 64) -> str:
    """Sanitiza nome de camada para arquivo compatível com Web/WordPress (ASCII, sem acentos, espaços -> '-')."""
    if not name or not name.strip():
        return fallback
    normalized = unicodedata.normalize("NFKD", name.strip())
    ascii_only = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9\s_-]", "", ascii_only)
    cleaned = re.sub(r"\s+", "-", cleaned.strip())
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    cleaned = cleaned.strip("-")[:max_len].rstrip("-")
    return cleaned if cleaned else fallback


def sanitize_filename(name: str, fallback: str = "camada") -> str:
    """Sanitiza o nome de uma camada para um nome de arquivo válido no Windows/Linux."""
    if not name or not name.strip():
        return fallback
    # Remove caracteres inválidos do Windows
    cleaned = re.sub(r'[\\/*?:"<>|]', '_', name.strip())
    # Remove espaços repetidos e caracteres de controle
    cleaned = re.sub(r'\s+', ' ', cleaned)
    # Limita tamanho do nome
    cleaned = cleaned[:100]
    return cleaned if cleaned else fallback


def scope_css(css_text: str, prefix: str, indent: str = "  ") -> str:
    """
    Prefixa todos os seletores CSS com um seletor pai (ex: 'body:not(.view-mobile)').
    Mantém intactas e válidas as declarações de propriedades dentro dos blocos { ... }.
    """
    lines = []
    in_block = False
    for line in css_text.splitlines():
        stripped = line.strip()
        if not stripped:
            lines.append("")
            continue
        if not in_block:
            if "{" in stripped:
                idx = line.find("{")
                selector_part = line[:idx].strip()
                rest = line[idx:]
                selectors = [s.strip() for s in selector_part.split(",") if s.strip()]
                scoped = ", ".join(f"{prefix} {s}" for s in selectors)
                lines.append(f"{indent}{scoped} {rest}")
                if "}" not in rest:
                    in_block = True
            else:
                lines.append(indent + line)
        else:
            lines.append(indent + line)
            if "}" in stripped:
                in_block = False
    return "\n".join(lines)


class PSDExtractor:
    def __init__(self, filepath_or_bytes, filename: Optional[str] = None):
        """Carrega o arquivo PSD a partir de um caminho de arquivo ou objeto bytes/io."""
        self.psd = PSDImage.open(filepath_or_bytes)
        if filename:
            self.filename = filename
        elif isinstance(filepath_or_bytes, (str, os.PathLike)):
            self.filename = os.path.basename(str(filepath_or_bytes))
        else:
            self.filename = "arquivo.psd"

        self.width = self.psd.width
        self.height = self.psd.height
        self.color_mode = getattr(self.psd, 'color_mode', 'RGB')
        self.depth = getattr(self.psd, 'depth', 8)
        self._layers_cache: Optional[List[Dict[str, Any]]] = None

    def get_info(self) -> Dict[str, Any]:
        """Retorna informações gerais sobre o PSD."""
        layers = self.get_layers_info()
        color_mode_str = getattr(self.color_mode, 'name', str(self.color_mode))
        has_preview = False
        try:
            if callable(getattr(self.psd, 'has_preview', None)):
                has_preview = self.psd.has_preview()
            else:
                has_preview = bool(getattr(self.psd, 'has_preview', False))
        except Exception:
            has_preview = False

        return {
            "filename": self.filename,
            "width": self.width,
            "height": self.height,
            "color_mode": color_mode_str,
            "depth": self.depth,
            "total_layers": len(layers),
            "has_preview": has_preview
        }

    def get_composite_image(self) -> Image.Image:
        """Renderiza e retorna a imagem completa composta (flattened) do PSD."""
        composite = self.psd.composite()
        if composite is None:
            # Fallback para topil se disponível
            composite = self.psd.topil()
        return composite

    def get_layers_info(self) -> List[Dict[str, Any]]:
        """
        Retorna a lista estruturada de todas as camadas extraíveis com metadados.
        """
        if self._layers_cache is not None:
            return self._layers_cache

        layers_info = []
        name_counts: Dict[str, int] = {}

        # Percorre todas as camadas recursivamente (descendants)
        for idx, layer in enumerate(self.psd.descendants()):
            is_group = layer.is_group()
            is_visible = getattr(layer, 'visible', True)
            kind = getattr(layer, 'kind', 'pixel')

            width = getattr(layer, 'width', 0)
            height = getattr(layer, 'height', 0)
            left = getattr(layer, 'left', 0)
            top = getattr(layer, 'top', 0)

            # Define se a camada possui dados de imagem válidos
            has_pixels = (width > 0 and height > 0)
            if is_group:
                # Grupos podem ser compostos se tiverem filhos visíveis
                has_pixels = True

            raw_name = layer.name or f"Camada_{idx+1}"
            safe_name = sanitize_filename(raw_name, f"camada_{idx+1}")

            # Gerenciamento de nomes duplicados
            if safe_name in name_counts:
                name_counts[safe_name] += 1
                unique_name = f"{safe_name}_{name_counts[safe_name]}"
            else:
                name_counts[safe_name] = 1
                unique_name = safe_name

            opacity = getattr(layer, 'opacity', 255)
            if isinstance(opacity, int):
                opacity_pct = round((opacity / 255.0) * 100)
            else:
                opacity_pct = 100

            blend_mode = getattr(layer, 'blend_mode', None)
            blend_mode_str = getattr(blend_mode, 'name', str(blend_mode)) if blend_mode else "normal"

            layers_info.append({
                "index": idx,
                "name": raw_name,
                "safe_name": unique_name,
                "is_group": is_group,
                "visible": is_visible,
                "kind": kind,
                "width": width,
                "height": height,
                "left": left,
                "top": top,
                "opacity": opacity_pct,
                "blend_mode": blend_mode_str,
                "has_pixels": has_pixels
            })

        self._layers_cache = layers_info
        return layers_info

    def get_layer_by_index(self, index: int) -> Optional[Layer]:
        """Recupera o objeto de camada original pelo índice."""
        for idx, layer in enumerate(self.psd.descendants()):
            if idx == index:
                return layer
        return None

    def render_layer_image(
        self,
        layer_index: int,
        mode: str = "cropped",
        format_type: str = "PNG"
    ) -> Optional[Image.Image]:
        """
        Renderiza uma camada específica.
        - mode='cropped': extrai apenas os pixels da camada (tamanho da camada).
        - mode='canvas': posiciona a camada no canvas original com transparência.
        """
        layer = self.get_layer_by_index(layer_index)
        if layer is None:
            return None

        img = None
        try:
            img = layer.composite()
        except Exception:
            try:
                img = layer.topil()
            except Exception:
                img = None

        if img is None:
            return None

        # Garante modo RGBA para preservar transparência
        if img.mode != 'RGBA':
            img = img.convert('RGBA')

        if mode == "canvas":
            # Cria um canvas transparente do tamanho do PSD completo
            canvas = Image.new("RGBA", (self.width, self.height), (0, 0, 0, 0))
            left = getattr(layer, 'left', 0)
            top = getattr(layer, 'top', 0)
            canvas.paste(img, (left, top), img)
            img = canvas

        # Ajuste de cores se o formato de saída for JPEG (sem canal alfa)
        if format_type.upper() in ["JPG", "JPEG"]:
            bg = Image.new("RGB", img.size, (255, 255, 255))
            bg.paste(img, mask=img.split()[3])  # Aplica máscara alfa sobre fundo branco
            img = bg

        return img

    def generate_thumbnail(self, img: Image.Image, max_size: Tuple[int, int] = (200, 200)) -> Image.Image:
        """Gera thumbnail proporcional de uma imagem."""
        thumb = img.copy()
        thumb.thumbnail(max_size, Image.Resampling.LANCZOS)
        return thumb

    def export_selection_to_zip(
        self,
        selected_indices: List[int],
        include_composite: bool = False,
        mode: str = "cropped",
        format_type: str = "PNG",
        quality: int = 90
    ) -> io.BytesIO:
        """
        Exporta as camadas selecionadas e/ou o composite para um arquivo ZIP em memória.
        """
        zip_buffer = io.BytesIO()
        layers_info = {info["index"]: info for info in self.get_layers_info()}

        format_ext = "jpg" if format_type.upper() in ["JPG", "JPEG"] else format_type.lower()
        save_format = "JPEG" if format_ext == "jpg" else format_type.upper()

        with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            # 1. Exporta composite se solicitado
            if include_composite:
                comp_img = self.get_composite_image()
                if comp_img:
                    if save_format == "JPEG" and comp_img.mode != "RGB":
                        bg = Image.new("RGB", comp_img.size, (255, 255, 255))
                        if comp_img.mode == "RGBA":
                            bg.paste(comp_img, mask=comp_img.split()[3])
                        else:
                            bg.paste(comp_img)
                        comp_img = bg

                    img_io = io.BytesIO()
                    save_args = {"format": save_format}
                    if save_format in ["JPEG", "WEBP"]:
                        save_args["quality"] = quality
                    comp_img.save(img_io, **save_args)
                    img_io.seek(0)

                    psd_base = os.path.splitext(self.filename)[0]
                    zip_file.writestr(f"{psd_base}_completo.{format_ext}", img_io.getvalue())

            # 2. Exporta cada camada selecionada
            for idx in selected_indices:
                info = layers_info.get(idx)
                if not info:
                    continue

                layer_img = self.render_layer_image(idx, mode=mode, format_type=save_format)
                if layer_img is None:
                    continue

                img_io = io.BytesIO()
                save_args = {"format": save_format}
                if save_format in ["JPEG", "WEBP"]:
                    save_args["quality"] = quality
                layer_img.save(img_io, **save_args)
                img_io.seek(0)

                clean_name = info["safe_name"]
                filename = f"{idx+1:03d}_{clean_name}.{format_ext}"
                zip_file.writestr(f"camadas/{filename}", img_io.getvalue())

        zip_buffer.seek(0)
        return zip_buffer

    def export_to_directory(
        self,
        output_dir: str,
        selected_indices: List[int],
        include_composite: bool = True,
        mode: str = "cropped",
        format_type: str = "PNG",
        quality: int = 90
    ) -> List[str]:
        """
        Salva as imagens diretamente em uma pasta local.
        Retorna lista de caminhos dos arquivos gerados.
        """
        os.makedirs(output_dir, exist_ok=True)
        saved_files = []
        layers_info = {info["index"]: info for info in self.get_layers_info()}

        format_ext = "jpg" if format_type.upper() in ["JPG", "JPEG"] else format_type.lower()
        save_format = "JPEG" if format_ext == "jpg" else format_type.upper()

        if include_composite:
            comp_img = self.get_composite_image()
            if comp_img:
                if save_format == "JPEG" and comp_img.mode != "RGB":
                    bg = Image.new("RGB", comp_img.size, (255, 255, 255))
                    if comp_img.mode == "RGBA":
                        bg.paste(comp_img, mask=comp_img.split()[3])
                    else:
                        bg.paste(comp_img)
                    comp_img = bg

                psd_base = os.path.splitext(self.filename)[0]
                out_path = os.path.join(output_dir, f"{psd_base}_completo.{format_ext}")
                save_args = {"format": save_format}
                if save_format in ["JPEG", "WEBP"]:
                    save_args["quality"] = quality
                comp_img.save(out_path, **save_args)
                saved_files.append(out_path)

        for idx in selected_indices:
            info = layers_info.get(idx)
            if not info:
                continue

            layer_img = self.render_layer_image(idx, mode=mode, format_type=save_format)
            if layer_img is None:
                continue

            clean_name = info["safe_name"]
            filename = f"{idx+1:03d}_{clean_name}.{format_ext}"
            out_path = os.path.join(output_dir, filename)

            save_args = {"format": save_format}
            if save_format in ["JPEG", "WEBP"]:
                save_args["quality"] = quality
            layer_img.save(out_path, **save_args)
            saved_files.append(out_path)

        return saved_files

    def generate_renderable_html(
        self,
        selected_indices: List[int],
        embed_base64: bool = False,
        images_dir_rel: str = "images",
        fit_to_selection: bool = False,
        responsive: bool = True,
        mobile_mode: str = "stack",
        layer_configs: Optional[Dict[str, Any]] = None,
        view_mode: str = "responsive",
        preview_mode: bool = False,
        include_view_modes: bool = False,
        images_only: bool = False
    ) -> Tuple[str, str, Dict[str, bytes]]:
        """
        Gera HTML renderizável reconstruindo apenas as camadas selecionadas do PSD.
        - images_only=True: retorna única e exclusivamente as tags <img src="..."> puras,
          sem nenhum CSS, <div>, <html>, <head>, <body> ou qualquer outro código.
        - fit_to_selection=True: ajusta o tamanho do artboard ao retângulo delimitador exato das
          camadas selecionadas.
        - mobile_mode: 'stack' (empilhamento vertical adaptativo) ou 'proportional' (canvas escalonado).
        - layer_configs: regras específicas por camada para Web/Mobile (target, mobile_behavior,
          mobile_align, mobile_order).
        - view_mode: 'responsive' (padrão adaptativo), 'desktop' (foco Web) ou 'mobile' (foco Mobile).
        - include_view_modes: True inclui classes .psd-web / .psd-mobile no CSS compartilhado.
        Retorna (html_completo, css_completo, dict_imagens_bytes).
        """
        layers_info = {info["index"]: info for info in self.get_layers_info()}
        configs = layer_configs or {}

        # Normaliza e deduplica os índices selecionados pelo usuário
        normalized_indices: List[int] = []
        seen_indices = set()
        for raw_idx in selected_indices:
            try:
                idx_int = int(raw_idx)
            except (TypeError, ValueError):
                continue
            if idx_int not in seen_indices:
                seen_indices.add(idx_int)
                normalized_indices.append(idx_int)

        # Filtra apenas camadas válidas selecionadas com pixels
        valid_indices = [
            idx for idx in normalized_indices
            if idx in layers_info and layers_info[idx]["has_pixels"] and layers_info[idx]["width"] > 0 and layers_info[idx]["height"] > 0
        ]

        doc_title = html.escape(os.path.splitext(self.filename)[0])

        # Se nenhuma camada válida for selecionada
        if not valid_indices:
            if images_only:
                return "", "", {}
            empty_html = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{doc_title}</title>
</head>
<body>
</body>
</html>
"""
            return empty_html, "", {}

        # Determina a área de corte do artboard para o modo Desktop
        if fit_to_selection:
            min_x = min(layers_info[idx]["left"] for idx in valid_indices)
            min_y = min(layers_info[idx]["top"] for idx in valid_indices)
            max_x = max(layers_info[idx]["left"] + layers_info[idx]["width"] for idx in valid_indices)
            max_y = max(layers_info[idx]["top"] + layers_info[idx]["height"] for idx in valid_indices)
            artboard_w = max(1, max_x - min_x)
            artboard_h = max(1, max_y - min_y)
            origin_x = min_x
            origin_y = min_y
        else:
            artboard_w = max(1, self.width)
            artboard_h = max(1, self.height)
            origin_x = 0
            origin_y = 0

        images_bytes: Dict[str, bytes] = {}
        layer_elements: List[str] = []
        desktop_rules: List[str] = []
        mobile_rules: List[str] = []

        blend_mode_map = {
            "normal": "normal",
            "multiply": "multiply",
            "screen": "screen",
            "overlay": "overlay",
            "darken": "darken",
            "lighten": "lighten",
            "color_dodge": "color-dodge",
            "color_burn": "color-burn",
            "hard_light": "hard-light",
            "soft_light": "soft-light",
            "difference": "difference",
            "exclusion": "exclusion",
            "hue": "hue",
            "saturation": "saturation",
            "color": "color",
            "luminosity": "luminosity"
        }

        # Ordena as camadas pelo índice para garantir hierarquia correta de z-index
        sorted_indices = sorted(valid_indices)

        for z_idx, idx in enumerate(sorted_indices, start=1):
            info = layers_info[idx]
            cfg = configs.get(idx) or configs.get(str(idx)) or {}

            target = cfg.get("target", "all")  # all, desktop, mobile
            mobile_align = cfg.get("mobile_align", "center")  # center, full, left, right
            mobile_order = cfg.get("mobile_order", z_idx)

            # Heurística inteligente de comportamento mobile
            mobile_behavior = cfg.get("mobile_behavior", "auto")
            w = info["width"]
            h = info["height"]

            if mobile_behavior == "auto":
                # Camadas que cobrem mais de 70% do canvas se comportam como plano de fundo
                if w >= artboard_w * 0.70 and h >= artboard_h * 0.70:
                    mobile_behavior = "bg"
                else:
                    mobile_behavior = "stack"

            # Em versões dedicadas Web/Mobile, inclui no HTML apenas as camadas visíveis naquele dispositivo
            if view_mode == "desktop" and target == "mobile":
                continue
            if view_mode == "mobile" and (target == "desktop" or mobile_behavior == "hide"):
                continue

            layer_img = self.render_layer_image(idx, mode="cropped", format_type="WEBP")
            if layer_img is None:
                continue

            img_buffer = io.BytesIO()
            layer_img.save(img_buffer, format="WEBP", quality=85, method=4)
            img_bytes = img_buffer.getvalue()

            clean_name = info["safe_name"]
            img_filename = f"{idx+1:03d}_{clean_name}.webp"
            images_bytes[img_filename] = img_bytes

            if embed_base64:
                b64_data = base64.b64encode(img_bytes).decode("utf-8")
                img_src = f"data:image/webp;base64,{b64_data}"
            else:
                img_src = f"{images_dir_rel}/{img_filename}"

            escaped_name = html.escape(info['name'], quote=True)

            if images_only:
                layer_elements.append(f'<img src="{img_src}" alt="{escaped_name}">')
                continue

            # Posição relativa ao artboard definido
            rel_left = info["left"] - origin_x
            rel_top = info["top"] - origin_y
            blend = blend_mode_map.get(info.get("blend_mode", "normal").lower(), "normal")

            # A imagem PNG extraída de layer.composite() já incorpora a opacidade e máscaras originais do PSD.
            # Aplicamos opacity no CSS apenas caso o usuário tenha definido um override em layer_configs.
            custom_opacity = cfg.get("opacity")

            # Cálculo proporcional para responsividade fluida mantendo proporção 1:1 exata conforme o PSD
            left_pct = (rel_left / artboard_w) * 100.0
            top_pct = (rel_top / artboard_h) * 100.0
            w_pct = (w / artboard_w) * 100.0
            h_pct = (h / artboard_h) * 100.0

            layer_class = f"psd-layer-{idx}"
            is_full_bg = (w >= artboard_w * 0.98 and h >= artboard_h * 0.98) or (rel_left <= 0 and rel_top <= 0 and w >= artboard_w and h >= artboard_h)

            lp = fmt_pct(left_pct)
            tp = fmt_pct(top_pct)
            wp = fmt_pct(w_pct)
            hp = fmt_pct(h_pct)

            # 1. Desktop
            if target == "mobile":
                d_rule = f".{layer_class} {{ display: none; }}"
            else:
                decls = [f"left: {lp}%", f"top: {tp}%", f"width: {wp}%", f"height: {hp}%", f"z-index: {z_idx}"]
                if custom_opacity is not None:
                    decls.append(f"opacity: {float(custom_opacity):.2f}")
                if blend != "normal":
                    decls.append(f"mix-blend-mode: {blend}")
                d_rule = f".{layer_class} {{ {'; '.join(decls)}; }}"
                if is_full_bg:
                    d_rule += f"\n.{layer_class} img {{ object-fit: cover; }}"
            desktop_rules.append(d_rule)

            # 2. Mobile (emite regra apenas quando difere do Desktop)
            m_rule = ""
            if target == "desktop" or mobile_behavior == "hide":
                m_rule = f".{layer_class} {{ display: none; }}"
            elif mobile_mode == "proportional" or mobile_behavior == "absolute":
                if target == "mobile" or mobile_mode == "stack":
                    m_decls = ["display: block", "position: absolute", f"left: {lp}%", f"top: {tp}%", f"width: {wp}%", f"height: {hp}%", f"z-index: {z_idx}"]
                    if custom_opacity is not None:
                        m_decls.append(f"opacity: {float(custom_opacity):.2f}")
                    if blend != "normal":
                        m_decls.append(f"mix-blend-mode: {blend}")
                    m_rule = f".{layer_class} {{ {'; '.join(m_decls)}; }}"
                    if is_full_bg:
                        m_rule += f"\n.{layer_class} img {{ object-fit: cover; }}"
            elif mobile_behavior == "bg":
                m_decls = ["display: block", "position: absolute", "top: 0", "left: 0", "width: 100%", "height: 100%", "z-index: 0"]
                if custom_opacity is not None:
                    m_decls.append(f"opacity: {float(custom_opacity):.2f}")
                m_rule = f".{layer_class} {{ {'; '.join(m_decls)}; }}\n.{layer_class} img {{ width: 100%; height: 100%; object-fit: cover; }}"
            else:  # mobile_behavior == "stack"
                if mobile_align == "full":
                    width_decl = "width: 100%"
                    margin_decl = "margin: 0"
                    img_decls = "width: 100%; height: auto;"
                elif mobile_align == "left":
                    width_decl = "width: auto"
                    margin_decl = "margin: 0 auto 0 0"
                    img_decls = "width: auto; max-width: 100%; height: auto;"
                elif mobile_align == "right":
                    width_decl = "width: auto"
                    margin_decl = "margin: 0 0 0 auto"
                    img_decls = "width: auto; max-width: 100%; height: auto;"
                else:
                    width_decl = "width: auto"
                    margin_decl = "margin: 0 auto"
                    img_decls = "width: auto; max-width: 100%; height: auto;"

                m_decls = ["display: block", "position: relative", "left: auto", "top: auto", width_decl, "max-width: 100%", "height: auto", f"order: {mobile_order}", f"z-index: {z_idx}", margin_decl]
                if custom_opacity is not None:
                    m_decls.append(f"opacity: {float(custom_opacity):.2f}")
                if blend != "normal":
                    m_decls.append(f"mix-blend-mode: {blend}")
                m_rule = f".{layer_class} {{ {'; '.join(m_decls)}; }}\n.{layer_class} img {{ {img_decls} }}"

            if m_rule:
                mobile_rules.append(m_rule)

            layer_elements.append(f'    <div class="psd-layer {layer_class}"><img src="{img_src}" alt="{escaped_name}"></div>')

        if images_only:
            pure_imgs_html = ("\n".join(layer_elements) + "\n") if layer_elements else ""
            return pure_imgs_html, "", images_bytes

        layers_html = "\n".join(layer_elements)
        desktop_css_content = "\n".join(desktop_rules)
        mobile_css_content = "\n".join(mobile_rules)

        stack_artboard_props = (
            "aspect-ratio: auto;\n"
            "  height: auto;\n"
            "  min-height: 240px;\n"
            "  display: flex;\n"
            "  flex-direction: column;\n"
            "  align-items: center;\n"
            "  gap: 16px;\n"
            "  padding: 24px 16px;"
        )
        stack_artboard_props_indented = (
            "aspect-ratio: auto;\n"
            "    height: auto;\n"
            "    min-height: 240px;\n"
            "    display: flex;\n"
            "    flex-direction: column;\n"
            "    align-items: center;\n"
            "    gap: 16px;\n"
            "    padding: 24px 16px;"
        )

        css_parts = [
            f"""body {{
  margin: 0;
}}

.psd-artboard,
.psd-artboard * {{
  box-sizing: border-box;
  margin: 0;
  padding: 0;
}}

.psd-artboard {{
  position: relative;
  width: 100%;
  max-width: {artboard_w}px;
  aspect-ratio: {artboard_w} / {artboard_h};
  overflow: hidden;
}}

.psd-layer {{
  position: absolute;
}}

.psd-layer img {{
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
}}"""
        ]

        has_mobile_diff = (mobile_mode == "stack") or bool(mobile_rules)

        if include_view_modes:
            if desktop_css_content:
                css_parts.append(desktop_css_content)

            if has_mobile_diff:
                media_blocks = []
                if mobile_mode == "stack":
                    media_blocks.append(f"  .psd-artboard:not(.psd-web) {{\n    {stack_artboard_props_indented}\n  }}")
                if mobile_css_content:
                    media_blocks.append(scope_css(mobile_css_content, ".psd-artboard:not(.psd-web)", indent="  "))
                css_parts.append("@media (max-width: 768px) {\n" + "\n".join(media_blocks) + "\n}")

                forced_mobile_blocks = []
                if mobile_mode == "stack":
                    forced_mobile_blocks.append(f".psd-artboard.psd-mobile {{\n  max-width: 480px;\n  {stack_artboard_props}\n}}")
                else:
                    forced_mobile_blocks.append(".psd-artboard.psd-mobile {\n  max-width: 480px;\n}")
                if mobile_css_content:
                    forced_mobile_blocks.append(scope_css(mobile_css_content, ".psd-artboard.psd-mobile", indent=""))
                css_parts.append("\n".join(forced_mobile_blocks))
            else:
                css_parts.append(".psd-artboard.psd-mobile {\n  max-width: 480px;\n}")

            if view_mode == "desktop":
                artboard_classes = "psd-artboard psd-web"
            elif view_mode == "mobile":
                artboard_classes = "psd-artboard psd-mobile"
            else:
                artboard_classes = "psd-artboard"
        else:
            artboard_classes = "psd-artboard"
            if view_mode == "desktop":
                if desktop_css_content:
                    css_parts.append(desktop_css_content)
            elif view_mode == "mobile":
                if mobile_mode == "stack":
                    css_parts.append(f".psd-artboard {{\n  max-width: 480px;\n  {stack_artboard_props}\n}}")
                else:
                    css_parts.append(".psd-artboard {\n  max-width: 480px;\n}")
                if desktop_css_content:
                    css_parts.append(desktop_css_content)
                if mobile_css_content:
                    css_parts.append(mobile_css_content)
            else:  # responsive
                if desktop_css_content:
                    css_parts.append(desktop_css_content)
                if has_mobile_diff:
                    media_blocks = []
                    if mobile_mode == "stack":
                        media_blocks.append(f"  .psd-artboard {{\n    {stack_artboard_props_indented}\n  }}")
                    if mobile_css_content:
                        indented_mobile = "\n".join(f"  {line}" if line.strip() else "" for line in mobile_css_content.splitlines())
                        media_blocks.append(indented_mobile)
                    css_parts.append("@media (max-width: 768px) {\n" + "\n".join(media_blocks) + "\n}")

        full_css = "\n\n".join(css_parts) + "\n"

        if embed_base64:
            style_tag = f"  <style>\n{full_css}  </style>"
        else:
            style_tag = '  <link rel="stylesheet" href="style.css">'

        html_content = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{doc_title}</title>
{style_tag}
</head>
<body>
  <div class="{artboard_classes}">
{layers_html}
  </div>
</body>
</html>
"""
        return html_content, full_css, images_bytes

    def export_html_to_zip(
        self,
        selected_indices: List[int],
        fit_to_selection: bool = False,
        responsive: bool = True,
        mobile_mode: str = "stack",
        layer_configs: Optional[Dict[str, Any]] = None
    ) -> io.BytesIO:
        """Gera pacote .ZIP com index.html no formato limpo Web & Mobile e pasta images/."""
        return export_combined_html_to_zip(
            web_extractor=self,
            web_selected_indices=selected_indices,
            mobile_extractor=None,
            mobile_selected_indices=None,
            fit_to_selection=fit_to_selection
        )

    def export_html_single_file(
        self,
        selected_indices: List[int],
        fit_to_selection: bool = False,
        responsive: bool = True,
        mobile_mode: str = "stack",
        layer_configs: Optional[Dict[str, Any]] = None,
        view_mode: str = "responsive"
    ) -> str:
        """Gera arquivo HTML único autônomo (Base64) no formato limpo Web & Mobile."""
        html_code, _ = generate_combined_web_mobile_html(
            web_extractor=self,
            web_selected_indices=selected_indices,
            mobile_extractor=None,
            mobile_selected_indices=None,
            embed_base64=True,
            fit_to_selection=fit_to_selection
        )
        return html_code

    def export_html_to_directory(
        self,
        output_dir: str,
        selected_indices: List[int],
        embed_base64: bool = False,
        fit_to_selection: bool = False,
        responsive: bool = True,
        mobile_mode: str = "stack",
        layer_configs: Optional[Dict[str, Any]] = None
    ) -> List[str]:
        """Salva index.html e pasta images/ em diretório local."""
        return export_combined_html_to_directory(
            output_dir=output_dir,
            web_extractor=self,
            web_selected_indices=selected_indices,
            mobile_extractor=None,
            mobile_selected_indices=None,
            embed_base64=embed_base64,
            fit_to_selection=fit_to_selection
        )


_BLEND_MODE_MAP = {
    "normal": "normal",
    "multiply": "multiply",
    "screen": "screen",
    "overlay": "overlay",
    "darken": "darken",
    "lighten": "lighten",
    "color_dodge": "color-dodge",
    "color_burn": "color-burn",
    "hard_light": "hard-light",
    "soft_light": "soft-light",
    "difference": "difference",
    "exclusion": "exclusion",
    "hue": "hue",
    "saturation": "saturation",
    "color": "color",
    "luminosity": "luminosity",
}


def _normalize_valid_indices(extractor: PSDExtractor, selected_indices: Optional[List[int]]) -> List[int]:
    """Normaliza, deduplica e filtra apenas camadas válidas com pixels do PSD."""
    layers_info = {info["index"]: info for info in extractor.get_layers_info()}
    if selected_indices is None:
        return sorted([
            info["index"] for info in layers_info.values()
            if info["has_pixels"] and not info["is_group"] and info.get("visible", True)
            and info["width"] > 0 and info["height"] > 0
        ])

    valid: List[int] = []
    seen = set()
    for raw_idx in selected_indices:
        try:
            idx_int = int(raw_idx)
        except (TypeError, ValueError):
            continue
        if idx_int in seen:
            continue
        seen.add(idx_int)
        info = layers_info.get(idx_int)
        if info and info["has_pixels"] and info["width"] > 0 and info["height"] > 0:
            valid.append(idx_int)
    return sorted(valid)


def _compute_artboard_bounds(
    extractor: PSDExtractor,
    valid_indices: List[int],
    fit_to_selection: bool
) -> Tuple[int, int, int, int]:
    """Retorna (artboard_w, artboard_h, origin_x, origin_y)."""
    if fit_to_selection and valid_indices:
        layers_info = {info["index"]: info for info in extractor.get_layers_info()}
        min_x = min(layers_info[idx]["left"] for idx in valid_indices)
        min_y = min(layers_info[idx]["top"] for idx in valid_indices)
        max_x = max(layers_info[idx]["left"] + layers_info[idx]["width"] for idx in valid_indices)
        max_y = max(layers_info[idx]["top"] + layers_info[idx]["height"] for idx in valid_indices)
        return max(1, max_x - min_x), max(1, max_y - min_y), min_x, min_y
    return max(1, extractor.width), max(1, extractor.height), 0, 0


def generate_combined_web_mobile_html(
    web_extractor: Optional[PSDExtractor] = None,
    web_selected_indices: Optional[List[int]] = None,
    mobile_extractor: Optional[PSDExtractor] = None,
    mobile_selected_indices: Optional[List[int]] = None,
    embed_base64: bool = False,
    images_base_url: str = "images",
    component_slug: Optional[str] = None,
    image_prefix: Optional[str] = None,
    fit_to_selection: bool = False,
    title: Optional[str] = None,
    webp_quality: int = 85
) -> Tuple[str, Dict[str, bytes]]:
    """
    Gera o HTML completo combinando o PSD Web (Desktop) e o PSD Mobile (Celular)
    em um único componente responsivo com escopo isolado e fundo transparente,
    convertendo todas as imagens para WebP:
      - Telas > 768px: exibe o artboard do PSD Web e oculta o Mobile.
      - Telas <= 768px: oculta o Web e exibe o artboard do PSD Mobile.
    Retorna (html_completo, dict_imagens_bytes).
    """
    primary_extractor = web_extractor or mobile_extractor
    if primary_extractor is None:
        empty_html = """<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Web & Mobile</title>
</head>
<body>
</body>
</html>
"""
        return empty_html, {}

    raw_title = (title or os.path.splitext(primary_extractor.filename)[0]).strip()
    escaped_title = html.escape(raw_title, quote=True)

    slug = slugify_css(component_slug or raw_title, fallback="psd")
    comp = f"{slug}-comp"

    raw_img_prefix = (image_prefix if image_prefix is not None and image_prefix.strip() else slug.replace("-", "_")).strip()
    img_prefix = sanitize_web_filename(raw_img_prefix, fallback="psd", max_len=40).replace("-", "_")

    base_url = (images_base_url or "images").strip().rstrip("/")
    quality = max(1, min(100, int(webp_quality)))
    images_bytes: Dict[str, bytes] = {}

    # === 1. Processa camadas WEB ===
    has_web = False
    web_w, web_h = 1920, 1080
    web_css_lines: List[str] = []
    web_html_lines: List[str] = []

    if web_extractor is not None:
        web_valid = _normalize_valid_indices(web_extractor, web_selected_indices)
        if web_valid:
            has_web = True
            web_layers_map = {info["index"]: info for info in web_extractor.get_layers_info()}
            web_w, web_h, web_ox, web_oy = _compute_artboard_bounds(web_extractor, web_valid, fit_to_selection)

            for idx in web_valid:
                info = web_layers_map[idx]
                layer_img = web_extractor.render_layer_image(idx, mode="cropped", format_type="WEBP")
                if layer_img is None:
                    continue

                buf = io.BytesIO()
                layer_img.save(buf, format="WEBP", quality=quality, method=4)
                img_bytes = buf.getvalue()

                safe_layer = sanitize_web_filename(info["name"], fallback=f"camada-{idx+1}")
                img_filename = f"{img_prefix}_{idx+1:03d}_{safe_layer}.webp"
                images_bytes[img_filename] = img_bytes

                if embed_base64:
                    b64 = base64.b64encode(img_bytes).decode("utf-8")
                    img_src = f"data:image/webp;base64,{b64}"
                else:
                    img_src = f"{base_url}/{img_filename}"

                rel_left = info["left"] - web_ox
                rel_top = info["top"] - web_oy
                w = info["width"]
                h = info["height"]

                left_pct = (rel_left / web_w) * 100.0
                top_pct = (rel_top / web_h) * 100.0
                w_pct = (w / web_w) * 100.0
                h_pct = (h / web_h) * 100.0
                z_idx = idx + 1

                blend = _BLEND_MODE_MAP.get(info.get("blend_mode", "normal").lower(), "normal")
                blend_str = f" mix-blend-mode: {blend};" if blend != "normal" else ""

                web_css_lines.append(
                    f"    .{comp}__artboard--web .psd-layer-{idx} {{ "
                    f"left: {left_pct:.4f}%; top: {top_pct:.4f}%; width: {w_pct:.4f}%; height: {h_pct:.4f}%; z-index: {z_idx};{blend_str} }}"
                )
                is_full_bg = (w >= web_w * 0.98 and h >= web_h * 0.98) or (rel_left <= 0 and rel_top <= 0 and w >= web_w and h >= web_h)
                if is_full_bg:
                    web_css_lines.append(f"    .{comp}__artboard--web .psd-layer-{idx} img {{ object-fit: cover; }}")

                alt_text = html.escape(info["name"], quote=True)
                web_html_lines.append(
                    f'        <div class="psd-layer psd-layer-{idx}"><img src="{img_src}" alt="{alt_text}"></div>'
                )

    # === 2. Processa camadas MOBILE ===
    has_mobile = False
    mob_w, mob_h = 1080, 1920
    mob_css_lines: List[str] = []
    mob_html_lines: List[str] = []

    if mobile_extractor is not None:
        mob_valid = _normalize_valid_indices(mobile_extractor, mobile_selected_indices)
        if mob_valid:
            has_mobile = True
            mob_layers_map = {info["index"]: info for info in mobile_extractor.get_layers_info()}
            mob_w, mob_h, mob_ox, mob_oy = _compute_artboard_bounds(mobile_extractor, mob_valid, fit_to_selection)

            for seq_z, idx in enumerate(mob_valid, start=1):
                info = mob_layers_map[idx]
                layer_img = mobile_extractor.render_layer_image(idx, mode="cropped", format_type="WEBP")
                if layer_img is None:
                    continue

                buf = io.BytesIO()
                layer_img.save(buf, format="WEBP", quality=quality, method=4)
                img_bytes = buf.getvalue()

                safe_layer = sanitize_web_filename(info["name"], fallback=f"camada-{idx+1}")
                img_filename = f"{img_prefix}_cel_{idx+1:03d}_{safe_layer}.webp"
                images_bytes[img_filename] = img_bytes

                if embed_base64:
                    b64 = base64.b64encode(img_bytes).decode("utf-8")
                    img_src = f"data:image/webp;base64,{b64}"
                else:
                    img_src = f"{base_url}/{img_filename}"

                rel_left = info["left"] - mob_ox
                rel_top = info["top"] - mob_oy
                w = info["width"]
                h = info["height"]

                left_pct = (rel_left / mob_w) * 100.0
                top_pct = (rel_top / mob_h) * 100.0
                w_pct = (w / mob_w) * 100.0
                h_pct = (h / mob_h) * 100.0

                blend = _BLEND_MODE_MAP.get(info.get("blend_mode", "normal").lower(), "normal")
                blend_str = f" mix-blend-mode: {blend};" if blend != "normal" else ""

                mob_css_lines.append(
                    f"    .{comp}__mob-{idx} {{ "
                    f"left: {fmt_pct(left_pct)}%; top: {fmt_pct(top_pct)}%; width: {fmt_pct(w_pct)}%; height: {fmt_pct(h_pct)}%; z-index: {seq_z};{blend_str} }}"
                )
                is_full_bg = (w >= mob_w * 0.98 and h >= mob_h * 0.98) or (rel_left <= 0 and rel_top <= 0 and w >= mob_w and h >= mob_h)
                if is_full_bg:
                    mob_css_lines.append(f"    .{comp}__mob-{idx} img {{ object-fit: cover; }}")

                alt_text = html.escape(info["name"], quote=True)
                mob_html_lines.append(
                    f'        <div class="{comp}__layer {comp}__mob-{idx}">\n'
                    f'          <img src="{img_src}" alt="{alt_text}">\n'
                    f'        </div>'
                )

    # === 3. Monta o CSS exatamente no formato do componente ===
    css_sections: List[str] = [
        f"""    .{comp},
    .{comp} *,
    .{comp} *::before,
    .{comp} *::after {{
      box-sizing: border-box;
      margin: 0;
      padding: 0;
    }}

    .{comp} {{
      --bc-font: 'arista', system-ui, -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;

      position: relative;
      width: 100%;
      background: transparent;
      font-family: var(--bc-font);
      font-weight: 400;
      display: flex;
      flex-direction: column;
      align-items: center;
      -webkit-tap-highlight-color: transparent;
    }}

    .{comp}__block {{
      width: 100%;
      flex-direction: column;
      align-items: center;
      background: transparent;
    }}"""
    ]

    if has_web and has_mobile:
        css_sections.append(
            f"""    /* Desktop / Web (> 768px): mostra Web e oculta Mobile */
    .{comp}__block--web {{
      display: flex;
      max-width: {web_w}px;
    }}

    .{comp}__block--mobile {{
      display: none;
      max-width: 480px;
    }}"""
        )
    elif has_web:
        css_sections.append(
            f"""    .{comp}__block--web {{
      display: flex;
      max-width: {web_w}px;
    }}"""
        )
    elif has_mobile:
        css_sections.append(
            f"""    .{comp}__block--mobile {{
      display: flex;
      max-width: 480px;
    }}"""
        )

    if has_web:
        web_rules_str = "\n".join(web_css_lines)
        css_sections.append(
            f"""    /* Artboard Web ({web_w} x {web_h}) */
    .{comp}__artboard--web {{
      position: relative;
      width: 100%;
      max-width: {web_w}px;
      aspect-ratio: {web_w} / {web_h};
      overflow: hidden;
      background: transparent;
    }}

    .{comp}__artboard--web .psd-layer {{
      position: absolute;
      mix-blend-mode: normal;
      display: block;
      background: transparent;
    }}

    .{comp}__artboard--web .psd-layer img {{
      display: block;
      width: 100%;
      height: 100%;
      object-fit: contain;
      pointer-events: none;
    }}

{web_rules_str}"""
        )

    if has_mobile:
        mob_rules_str = "\n".join(mob_css_lines)
        css_sections.append(
            f"""    /* Artboard Mobile ({mob_w} x {mob_h}) */
    .{comp}__artboard--mobile {{
      position: relative;
      width: 100%;
      max-width: 480px;
      aspect-ratio: {mob_w} / {mob_h};
      overflow: hidden;
      background: transparent;
    }}

    .{comp}__artboard--mobile .{comp}__layer {{
      position: absolute;
      background: transparent;
    }}

    .{comp}__artboard--mobile .{comp}__layer img {{
      display: block;
      width: 100%;
      height: 100%;
      object-fit: contain;
      pointer-events: none;
    }}

{mob_rules_str}"""
        )

    if has_web and has_mobile:
        css_sections.append(
            f"""    /* Mobile (<= 768px): oculta Web e mostra Mobile */
    @media (max-width: 768px) {{
      .{comp}__block--web {{
        display: none;
      }}

      .{comp}__block--mobile {{
        display: flex;
      }}
    }}"""
        )

    full_css = "\n\n".join(css_sections)

    # === 4. Monta o HTML ===
    body_blocks: List[str] = []
    if has_web:
        web_layers_html = "\n".join(web_html_lines)
        body_blocks.append(
            f"""    <!-- Visão Web -->
    <div class="{comp}__block {comp}__block--web">
      <div class="psd-artboard {comp}__artboard--web">
{web_layers_html}
      </div>
    </div>"""
        )

    if has_mobile:
        mob_layers_html = "\n".join(mob_html_lines)
        body_blocks.append(
            f"""    <!-- Visão Mobile -->
    <div class="{comp}__block {comp}__block--mobile">
      <div class="psd-artboard {comp}__artboard--mobile">
{mob_layers_html}
      </div>
    </div>"""
        )

    blocks_html = "\n\n".join(body_blocks)

    html_content = f"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>{escaped_title} — Web & Mobile</title>
  <style>
{full_css}
  </style>
</head>
<body>
  <section class="{comp}" id="{slug}-web-mobile" aria-label="{escaped_title}">
{blocks_html}
  </section>
</body>
</html>
"""
    return html_content, images_bytes


def export_combined_html_to_zip(
    web_extractor: Optional[PSDExtractor] = None,
    web_selected_indices: Optional[List[int]] = None,
    mobile_extractor: Optional[PSDExtractor] = None,
    mobile_selected_indices: Optional[List[int]] = None,
    images_base_url: str = "images",
    component_slug: Optional[str] = None,
    image_prefix: Optional[str] = None,
    fit_to_selection: bool = False,
    title: Optional[str] = None,
    webp_quality: int = 85
) -> io.BytesIO:
    """Gera um ZIP contendo index.html (Web & Mobile) e a pasta images/ com as peças selecionadas em WebP."""
    html_code, images_bytes = generate_combined_web_mobile_html(
        web_extractor=web_extractor,
        web_selected_indices=web_selected_indices,
        mobile_extractor=mobile_extractor,
        mobile_selected_indices=mobile_selected_indices,
        embed_base64=False,
        images_base_url=images_base_url or "images",
        component_slug=component_slug,
        image_prefix=image_prefix,
        fit_to_selection=fit_to_selection,
        title=title,
        webp_quality=webp_quality
    )

    zip_buffer = io.BytesIO()
    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("index.html", html_code)
        for img_name, img_data in images_bytes.items():
            zf.writestr(f"images/{img_name}", img_data)

    zip_buffer.seek(0)
    return zip_buffer


def export_combined_html_to_directory(
    output_dir: str,
    web_extractor: Optional[PSDExtractor] = None,
    web_selected_indices: Optional[List[int]] = None,
    mobile_extractor: Optional[PSDExtractor] = None,
    mobile_selected_indices: Optional[List[int]] = None,
    embed_base64: bool = False,
    images_base_url: str = "images",
    component_slug: Optional[str] = None,
    image_prefix: Optional[str] = None,
    fit_to_selection: bool = False,
    title: Optional[str] = None,
    webp_quality: int = 85
) -> List[str]:
    """Salva index.html (Web & Mobile) e a pasta images/ (em WebP) em uma pasta local."""
    os.makedirs(output_dir, exist_ok=True)
    saved_paths: List[str] = []

    html_code, images_bytes = generate_combined_web_mobile_html(
        web_extractor=web_extractor,
        web_selected_indices=web_selected_indices,
        mobile_extractor=mobile_extractor,
        mobile_selected_indices=mobile_selected_indices,
        embed_base64=embed_base64,
        images_base_url=images_base_url or "images",
        component_slug=component_slug,
        image_prefix=image_prefix,
        fit_to_selection=fit_to_selection,
        title=title,
        webp_quality=webp_quality
    )

    html_path = os.path.join(output_dir, "index.html")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(html_code)
    saved_paths.append(html_path)

    if not embed_base64 and images_bytes:
        images_dir = os.path.join(output_dir, "images")
        os.makedirs(images_dir, exist_ok=True)
        for img_name, img_data in images_bytes.items():
            img_path = os.path.join(images_dir, img_name)
            with open(img_path, "wb") as f:
                f.write(img_data)
            saved_paths.append(img_path)

    return saved_paths

import logging

logger = logging.getLogger(__name__)


class Context:
    def __init__(self, checker, newcontext):
        self.checker = checker
        self.newcontext = newcontext

    def __enter__(self):
        self.checker.context.extend(self.newcontext)

    def __exit__(self, type, value, traceback):
        self.checker.context.pop()


class CompatibilityChecker:

    def __init__(self, fonts, default_source_idx=0):
        """Initialize the CompatibilityChecker with a list of fonts and optional default source index."""
        self.fonts = fonts
        self.default_source_idx = default_source_idx
        self.context = []
        self.errors = []

    @staticmethod
    def glyph_is_empty(glyph):
        """Check if a glyph is empty (has no contours or components)."""
        # A glyph is empty if it has no contours
        # glyphs typically have a 'contours' attribute that is a list
        if hasattr(glyph, 'contours'):
            return len(glyph.contours) == 0
        # If no contours attribute, check if glyph is iterable with length
        if hasattr(glyph, '__len__'):
            return len(glyph) == 0
        return True

    def check(self):
        """Perform the compatibility check on all fonts."""
        # This would typically iterate through glyphs and check compatibility
        # For now, return the errors collected
        return self.errors

    def check_glyph(self, glyphs, default_is_empty=False):
        """Check if glyphs from different fonts are compatible."""
        # If default is empty, all should be empty
        if default_is_empty:
            for glyph in glyphs:
                if not self.glyph_is_empty(glyph):
                    self.errors.append(f"Expected empty glyph but found non-empty")
            return
        
        # Check that all glyphs have the same number of contours
        self.check_contours([g for g in glyphs if hasattr(g, 'contours')])

    def check_contours(self, contours):
        """Check if contours are compatible (same count)."""
        if not contours:
            return
        
        contour_counts = [len(c) for c in contours]
        if len(set(contour_counts)) > 1:
            self.errors.append(f"Contour count mismatch: {contour_counts}")

    def ensure_all_same(self, func, objs, what):
        """Ensure all objects return the same value for the given function."""
        results = [func(obj) for obj in objs]
        if len(set(results)) > 1:
            self.errors.append(f"{what} mismatch: {results}")

    def _name_for(self, font):
        """Get a name for the font."""
        if hasattr(font, 'name'):
            return font.name
        return str(font)

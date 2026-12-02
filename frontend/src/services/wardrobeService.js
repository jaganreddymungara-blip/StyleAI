import axios from "axios";
import { API_BASE_URL } from "../config/api";

const getAuthHeaders = () => {
  const token = localStorage.getItem("token");

  if (!token) {
    throw new Error("Authentication token not found. Please login again.");
  }

  return {
    Authorization: `Bearer ${token}`,
  };
};


// =====================================================
// GET USER WARDROBE
// =====================================================

export const getWardrobe = async () => {
  const response = await axios.get(
    `${API_BASE_URL}/wardrobe/`,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};


// =====================================================
// UPLOAD CLOTHING
// =====================================================

export const uploadClothing = async (formData) => {
  const response = await axios.post(
    `${API_BASE_URL}/wardrobe/upload`,
    formData,
    {
      headers: {
        ...getAuthHeaders(),
        "Content-Type": "multipart/form-data",
      },
    }
  );

  return response.data;
};


// =====================================================
// UPDATE CLOTHING
// =====================================================

export const updateClothing = async (clothingId, clothingData) => {
  const response = await axios.put(
    `${API_BASE_URL}/wardrobe/${clothingId}`,
    clothingData,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};


// =====================================================
// DELETE CLOTHING
// =====================================================

export const deleteClothing = async (itemId) => {
  const response = await axios.delete(
    `${API_BASE_URL}/wardrobe/${itemId}`,
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};


// =====================================================
// TOGGLE FAVORITE
// =====================================================

export const toggleFavorite = async (itemId) => {
  const response = await axios.patch(
    `${API_BASE_URL}/wardrobe/${itemId}/favorite`,
    {},
    {
      headers: getAuthHeaders(),
    }
  );

  return response.data;
};